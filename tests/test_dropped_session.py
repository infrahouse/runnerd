"""Tests for a runner whose multipass exec session drops: the slot follows it again instead of restoring under it."""

import logging
import os
import subprocess
import threading
import time
from typing import Iterator, List, Optional

import pytest

import runnerd
from runnerd import RUNNER_SCRIPT, Multipass, MultipassError, Slot


class FakeProcess:
    """A finished multipass exec session: its output, and its exit code."""

    def __init__(self, lines: List[str], returncode: int) -> None:
        self.stdout = list(lines)
        self.returncode = returncode
        self.killed = False

    def wait(self) -> int:
        """The session's exit code."""
        return self.returncode

    def poll(self) -> int:
        """Finished."""
        return self.returncode

    def terminate(self) -> None:
        """Nothing to end."""

    def kill(self) -> None:
        """Records the kill."""
        self.killed = True


class FakeMultipass:
    """
    The Multipass methods serve_one_job() calls. The answers to state() and runner_alive() come from lists, in order;
    an exception in a list is raised. events records the calls, shared with FakeGitHub.
    """

    def __init__(self, events: list, alive: list, states: list = ()) -> None:
        self.events = events
        self.alive = list(alive)
        self.states = list(states)
        # By slot: when a confirmed turn-off of its VM began, as Multipass.turned_off_at.
        self.turned_off_at: dict = {}

    def runner(self, _name, _jit_config):
        """The first session: it ends with exit code 255, as a dropped multipass exec does."""
        self.events.append("runner")
        return FakeProcess(["Listening for Jobs", "Running job: test"], 255)

    def follow(self, _name):
        """A later session, which ends when the runner does."""
        self.events.append("follow")
        return FakeProcess(["Job test completed with result: Succeeded"], 0)

    def turned_off_after(self, name, moment):
        """Whether a confirmed turn-off of the slot's VM began after the moment."""
        return self.turned_off_at.get(name, float("-inf")) > moment

    def state(self, _name):
        """The next state in states; Running once they run out."""
        return next_answer(self.states, default="Running")

    def runner_alive(self, _name):
        """The next answer in alive."""
        self.events.append("alive?")
        return next_answer(self.alive)


class FakeGitHub:
    """The GitHub methods a slot calls: runner 7, whose busy answer is busy."""

    def __init__(self, events: list, busy: object = True, deleted: bool = True) -> None:
        self.events = events
        self.busy_answer = busy
        self.deleted = deleted

    def jit_config(self, _name):
        """Runner 7's configuration."""
        return 7, "encoded-jit-config"

    def busy(self, _runner_id):
        """Records the question, and answers busy."""
        self.events.append("busy?")
        return self.busy_answer

    def delete(self, _runner_id):
        """Records the deregistration; deleted says whether GitHub found the runner to delete."""
        self.events.append("delete")
        return self.deleted


def next_answer(answers: list, default: object = None) -> object:
    """
    A fake's next answer.

    :param answers: the answers left, in order; the first is removed.
    :param default: the answer once none are left.
    :return: the answer.
    :raises Exception: the answer, when it's an exception.
    """
    answer = answers.pop(0) if answers else default
    if isinstance(answer, Exception):
        raise answer
    return answer


def make_slot(multipass, github) -> Slot:
    """A slot named mac-1 on the fakes, not draining."""
    return Slot("mac-1", None, multipass, github, threading.Event())


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    """The slot asks again at once instead of after a minute."""
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 0)


def test_runner_that_exited_is_not_followed():
    """When the session ends because the runner exited, the slot deregisters it and moves on."""
    events: list = []
    make_slot(FakeMultipass(events, alive=[False]), FakeGitHub(events)).serve_one_job()
    assert events == ["runner", "alive?", "delete"]


def test_dropped_session_is_followed_until_the_runner_exits(caplog):
    """A session that drops while the runner runs is followed again; the runner is deregistered only after that."""
    caplog.set_level(logging.INFO, logger="runnerd")
    events: list = []
    make_slot(FakeMultipass(events, alive=[True, False]), FakeGitHub(events)).serve_one_job()
    assert events == ["runner", "alive?", "follow", "alive?", "delete"]
    assert "the runner still runs: following it again" in caplog.text
    assert "Job test completed" in caplog.text


def test_failed_reattachment_keeps_the_registration(caplog):
    """
    When following a runner that still runs fails to start, the slot tries again within the same job: it keeps the
    runner's registration, and doesn't restore the slot under its job.
    """
    events: list = []
    multipass = FakeMultipass(events, alive=[True, True, False])
    failures = [MultipassError("could not run multipass: [Errno 24] Too many open files")]
    started = multipass.follow

    def follow_fails_once(name):
        if failures:
            events.append("follow")
            raise failures.pop()
        return started(name)

    multipass.follow = follow_fails_once
    make_slot(multipass, FakeGitHub(events)).serve_one_job()
    assert events == ["runner", "alive?", "follow", "alive?", "follow", "alive?", "delete"]
    assert "could not follow runner" in caplog.text


def test_sessions_that_drop_at_once_are_paced(monkeypatch):
    """A session that ends soon after it started isn't followed by another at once: the slot waits RETRY_SECONDS."""
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 0.3)
    events: list = []
    multipass = FakeMultipass(events, alive=[True, True, False])
    times = {}
    for name in ("runner", "follow"):
        method = getattr(multipass, name)

        def timed(*args, method=method, name=name):
            times[name] = time.monotonic()
            return method(*args)

        setattr(multipass, name, timed)
    make_slot(multipass, FakeGitHub(events)).serve_one_job()
    assert events == ["runner", "alive?", "alive?", "follow", "alive?", "delete"]
    assert times["follow"] - times["runner"] >= 0.3


def test_released_runner_is_not_followed():
    """A runner the slot released while it was idle isn't followed, though it may still run; the slot isn't asked."""
    events: list = []
    multipass = FakeMultipass(events, alive=[True])
    slot = make_slot(multipass, FakeGitHub(events, busy=False))
    started = multipass.runner

    def runner_then_release(name, jit_config):
        session = started(name, jit_config)
        slot.release_if_idle()
        return session

    multipass.runner = runner_then_release
    slot.serve_one_job()
    assert events == ["runner", "busy?", "delete", "delete"]


def test_runner_github_doesnt_know_is_followed():
    """
    A runner that still runs is followed whatever GitHub says: a 404 can be a token that can't see it. Only the slot
    is asked.
    """
    events: list = []
    make_slot(FakeMultipass(events, alive=[True, False]), FakeGitHub(events, busy=None)).serve_one_job()
    assert events == ["runner", "alive?", "follow", "alive?", "delete"]


@pytest.mark.parametrize(
    "busy, deleted, expected",
    [
        (False, True, ["busy?", "delete", "terminate"]),
        (True, True, ["busy?"]),
        (None, True, ["busy?"]),
        (False, False, ["busy?", "delete"]),
    ],
)
def test_release_if_idle(busy, deleted, expected):
    """
    Only a runner GitHub says is idle, and then deletes, is released: not a busy one, nor one GitHub doesn't know (a
    404 to the question or to the delete), which may be running a job the token can't see.
    """
    events: list = []
    slot = make_slot(FakeMultipass(events, alive=[]), FakeGitHub(events, busy=busy, deleted=deleted))
    session = FakeProcess([], 0)
    session.poll = lambda: None
    session.terminate = lambda: events.append("terminate")
    slot.runner_id, slot.process = 7, session
    slot.release_if_idle()
    assert slot.released is (expected[-1] == "terminate")
    assert events == expected


def test_stopped_vm_means_the_runner_is_gone():
    """A slot whose VM is stopped has no runner left; the slot doesn't ask the VM."""
    events: list = []
    make_slot(FakeMultipass(events, alive=[], states=["Stopped"]), FakeGitHub(events)).serve_one_job()
    assert events == ["runner", "delete"]


@pytest.mark.parametrize(
    "states, alive",
    [
        ([MultipassError("list timed out")], [False]),
        (["Unknown"], [False]),
        ([], [MultipassError("exec failed"), False]),
    ],
)
def test_asks_again_until_it_can_tell(caplog, states, alive):
    """When multipass can't tell whether the runner still runs, the slot asks again; it never guesses."""
    events: list = []
    make_slot(FakeMultipass(events, alive=alive, states=states), FakeGitHub(events)).serve_one_job()
    assert events[-1] == "delete"
    assert "busy?" not in events
    assert "can't tell whether runner 7 still runs" in caplog.text


@pytest.mark.parametrize(
    "slot_turned_off, began, expected",
    [
        ("mac-1", "after the runner started", ["runner", "delete"]),
        ("mac-1", "before the runner started", ["runner", "alive?", "follow", "alive?", "delete"]),
        ("mac-2", "after the runner started", ["runner", "alive?", "follow", "alive?", "delete"]),
    ],
)
def test_recovery_during_the_session(slot_turned_off, began, expected):
    """
    A recovery that turned the slot's VM off, in a turn-off that began after the runner started, took the runner with
    it: the slot doesn't ask the VM. One whose turn-off began before the runner started (its result came in late, the
    slot having restored the VM since), or that turned another slot's VM off, leaves the slot to ask as usual.
    """
    events: list = []
    multipass = FakeMultipass(events, alive=[True, False])
    started = multipass.runner
    before = time.monotonic()

    def runner_then_recovery(name, jit_config):
        session = started(name, jit_config)
        multipass.turned_off_at[slot_turned_off] = before if began == "before the runner started" else time.monotonic()
        return session

    multipass.runner = runner_then_recovery
    make_slot(multipass, FakeGitHub(events)).serve_one_job()
    assert events == expected


def test_kill_ends_the_wait(monkeypatch):
    """The second stop signal (kill) ends a slot's wait for an answer at once."""
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 30)
    events: list = []
    slot = make_slot(FakeMultipass(events, alive=[], states=[MultipassError("timeout")] * 10), FakeGitHub(events))
    thread = threading.Thread(target=slot.serve_one_job)
    thread.start()
    time.sleep(0.2)
    slot.kill()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert events == ["runner", "delete"]


@pytest.mark.parametrize("stdout, expected", [("alive\n", True), ("gone\n", False)])
def test_runner_alive_reads_the_slots_answer(cli, stdout, expected):
    """runner_alive() asks the slot's script, as the runner user, and reads its one-word answer."""
    cli.exec_stdout = stdout
    assert Multipass("multipass").runner_alive("mac-1") is expected
    assert cli.commands("exec") == [
        ["exec", "mac-1", "--", "sudo", "-u", "runner", "-H", "bash", "/tmp/runner.sh", "alive"]
    ]


@pytest.mark.parametrize("stdout", ["", "sudo: unknown user runner", "alive\ngone"])
def test_runner_alive_doesnt_guess(cli, stdout):
    """Any other answer is a MultipassError: neither alive nor gone."""
    cli.exec_stdout = stdout
    with pytest.raises(MultipassError, match="the slot answered"):
        Multipass("multipass").runner_alive("mac-1")


def test_runner_alive_when_exec_fails(cli):
    """A failed multipass exec is a MultipassError, not a runner that's gone."""
    cli.failures["exec"] = (2, "exec failed: ssh connection failed")
    with pytest.raises(MultipassError, match="ssh connection failed"):
        Multipass("multipass").runner_alive("mac-1")


@pytest.mark.usefixtures("cli")
def test_sessions_run_the_script(monkeypatch):
    """runner() runs the script's run mode with the JIT configuration, follow() its follow mode, both as runner."""
    started = []
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or FakeProcess([], 0))
    multipass = Multipass("multipass")
    multipass.runner("mac-1", "encoded-jit-config")
    multipass.follow("mac-1")
    prefix = ["multipass", "exec", "mac-1", "--", "sudo", "-u", "runner", "-H", "bash", "/tmp/runner.sh"]
    assert started == [prefix + ["run", "encoded-jit-config"], prefix + ["follow"]]


def running_session() -> FakeProcess:
    """
    :return: a multipass exec session that is still running.
    """
    session = FakeProcess([], 0)
    session.poll = lambda: None
    return session


@pytest.mark.parametrize("after_off", ["exits", "hangs"])
def test_recovery_counts_only_vms_confirmed_off(cli, caplog, after_off):
    """
    recover() records a slot's VM as turned off only once its script says Off, and then even if PowerShell hangs after
    saying so. It ends each VM's sessions after its turn-off, so that each slot asks, also when the service then
    fails to start.
    """

    def answer(script: str) -> subprocess.CompletedProcess:
        if "Get-VM -Name 'windows-1'" in script:
            if after_off == "hangs":
                raise subprocess.TimeoutExpired("powershell", 120, output=b"off\r\n")
            return subprocess.CompletedProcess([], 0, "off\r\n", "")
        if "Get-VM -Name 'windows-2'" in script:
            return subprocess.CompletedProcess([], 1, "", "Hyper-V was unable to find a virtual machine")
        if "Start-Service" in script:
            raise subprocess.TimeoutExpired("powershell", 120)
        return subprocess.CompletedProcess([], 0, "", "")

    cli.powershell = answer
    multipass = Multipass("multipass", recover_slots=["windows-1", "windows-2"])
    sessions = {"windows-1": [running_session()], "windows-2": [running_session()]}
    multipass.sessions = {name: list(slot_sessions) for name, slot_sessions in sessions.items()}
    before = time.monotonic()
    multipass.recover()
    assert multipass.turned_off_after("windows-1", before)
    assert not multipass.turned_off_after("windows-1", time.monotonic())
    assert not multipass.turned_off_after("windows-2", before)
    assert all(session.killed for slot_sessions in sessions.values() for session in slot_sessions)
    assert "windows-2 not confirmed off" in caplog.text
    assert "restarting multipassd failed (exit None): took over 120 s" in caplog.text
    assert ["Stop-Process" in cli.scripts[0], "Start-Service" in cli.scripts[-1]] == [True, True]
    assert not cli.commands("list"), "multipassd isn't waited for when its service didn't start"


@pytest.mark.usefixtures("cli")
def test_recovery_leaves_sessions_that_start_during_a_turn_off():
    """
    A session that starts while its VM's turn-off runs is for a runner the turn-off may not have touched: recover()
    leaves it, and records the turn-off as beginning before that runner started.
    """
    multipass = Multipass("multipass", recover_slots=["windows-1"])
    earlier, later = running_session(), running_session()
    multipass.sessions = {"windows-1": [earlier]}
    moments = {}
    turn_off = multipass._turn_off  # pylint: disable=protected-access

    def turn_off_while_a_runner_starts(name):
        moments["runner started"] = time.monotonic()
        multipass.sessions.setdefault(name, []).append(later)
        return turn_off(name) or True

    multipass._turn_off = turn_off_while_a_runner_starts  # pylint: disable=protected-access
    multipass.recover()
    assert earlier.killed and not later.killed
    assert not multipass.turned_off_after("windows-1", moments["runner started"])


def test_one_recovery_at_a_time(monkeypatch):
    """
    Timeouts during a recovery don't start another, and the interval to the next counts from the end of the one
    that ran.
    """
    multipass = Multipass("multipass", recover_slots=["windows-1"])
    entered, release = threading.Event(), threading.Event()
    recoveries = []

    def slow_recovery():
        recoveries.append(time.monotonic())
        entered.set()
        release.wait(5)

    monkeypatch.setattr(multipass, "recover", slow_recovery)
    first = threading.Thread(target=lambda: [multipass.timed_out() for _ in range(runnerd.RECOVER_AFTER_TIMEOUTS)])
    first.start()
    assert entered.wait(5)
    monkeypatch.setattr(runnerd, "RECOVER_INTERVAL_SECONDS", 0)
    for _ in range(runnerd.RECOVER_AFTER_TIMEOUTS * 2):
        multipass.timed_out()
    assert len(recoveries) == 1, "no second recovery while the first runs"
    release.set()
    first.join(5)
    assert multipass.last_recovery >= recoveries[0]
    assert not multipass.recovering


def run_script(tmp_path, *args: str, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """
    Runs RUNNER_SCRIPT with the runner user's home in tmp_path.

    :param args: the mode and its arguments.
    :param env: the script's environment; this process's when None.
    :return: the finished script.
    """
    script = tmp_path / "runner.sh"
    script.write_text(RUNNER_SCRIPT.replace("/home/runner", str(tmp_path)), encoding="utf-8")
    return subprocess.run(
        ["bash", str(script), *args], capture_output=True, text=True, check=False, timeout=10, env=env
    )


@pytest.fixture(name="stand_in_runner")
def fixture_stand_in_runner(tmp_path) -> Iterator[subprocess.Popen]:
    """
    A process running tmp_path/actions-runner/run.sh as the script's run mode starts the runner, until the test ends.

    :return: the process.
    """
    (tmp_path / "actions-runner").mkdir()
    run_sh = tmp_path / "actions-runner" / "run.sh"
    run_sh.write_text("sleep 30\n", encoding="utf-8")
    process = subprocess.Popen(["/bin/bash", str(run_sh), "--jitconfig", "x"])  # pylint: disable=consider-using-with
    yield process
    process.kill()
    process.wait()


def test_script_is_valid_bash():
    """The script parses."""
    subprocess.run(["bash", "-n"], input=RUNNER_SCRIPT, text=True, check=True)


def test_script_alive_without_a_runner(tmp_path):
    """With no run.sh running, alive answers gone, and follow ends at once."""
    assert run_script(tmp_path, "alive").stdout == "gone\n"
    follow = run_script(tmp_path, "follow")
    assert (follow.returncode, follow.stdout) == (0, "")


def test_script_alive_needs_no_record(tmp_path, stand_in_runner):
    """
    alive finds the runner by its command line, so there is no record of it to lose: a runner that runs is alive,
    and gone once it has exited.
    """
    assert not list(tmp_path.glob("*.pid"))
    assert run_script(tmp_path, "alive").stdout == "alive\n"
    stand_in_runner.kill()
    stand_in_runner.wait()
    assert run_script(tmp_path, "alive").stdout == "gone\n"


@pytest.mark.parametrize(
    "decoy",
    [
        ["tail", "-f", "{run_sh}"],
        ["/bin/bash", "{run_sh}", "--version"],
        ["bash", "{run_sh}", "--jitconfig", "x"],
        ["/bin/sh", "-c", "sleep 30", "/bin/bash", "{run_sh}", "--jitconfig", "x"],
    ],
)
def test_script_alive_ignores_other_processes_that_name_run_sh(tmp_path, stand_in_runner, decoy):
    """
    Only the runner's own invocation counts: a process that names run.sh and outlives the runner (tail -f run.sh, a
    run.sh without a JIT configuration, or one whose command line holds the invocation further along) doesn't keep
    the runner alive, nor follow waiting.
    """
    run_sh = str(tmp_path / "actions-runner" / "run.sh")
    with subprocess.Popen([part.format(run_sh=run_sh) for part in decoy]) as other:
        try:
            assert run_script(tmp_path, "alive").stdout == "alive\n"
            stand_in_runner.kill()
            stand_in_runner.wait()
            assert other.poll() is None
            assert run_script(tmp_path, "alive").stdout == "gone\n"
            follow = run_script(tmp_path, "follow")
            assert (follow.returncode, follow.stdout) == (0, "")
        finally:
            other.kill()


def test_script_alive_when_pgrep_fails(tmp_path, stand_in_runner):
    """When pgrep itself fails, alive answers neither alive nor gone, and exits non-zero."""
    assert stand_in_runner.poll() is None
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "pgrep").write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    (fake_bin / "pgrep").chmod(0o755)
    result = run_script(tmp_path, "alive", env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"})
    assert (result.returncode, result.stdout) == (1, "")
    assert "pgrep exited 3" in result.stderr


def test_script_refuses_an_unknown_mode(tmp_path):
    """A mode the script doesn't have is an error."""
    result = run_script(tmp_path, "restart")
    assert result.returncode == 2
    assert "usage" in result.stderr
