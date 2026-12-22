"""Tests for a runner whose multipass exec session drops: the slot follows it again instead of restoring under it."""

import logging
import signal
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import List

import pytest

import runnerd
from runnerd import Multipass, MultipassError, Pool, Slot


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
        # Windows: a VM multipass can't say how it is, Hyper-V is asked about (hyperv_state()).
        self.hyperv = False
        self.hyperv_states: list = []

    def runner(self, _name, _jit_config):
        """The first session: it ends with exit code 255, as a dropped multipass exec does."""
        self.events.append("runner")
        return FakeProcess(["Listening for Jobs", "Running job: test"], 255)

    def follow(self, _name):
        """A later session, which ends when the runner does."""
        self.events.append("follow")
        return FakeProcess(["Job test completed with result: Succeeded"], 0)

    def hyperv_state(self, _name):
        """The next state in hyperv_states."""
        self.events.append("hyper-v?")
        return next_answer(self.hyperv_states)

    def state(self, _name):
        """The next state in states; Running once they run out."""
        return next_answer(self.states, default="Running")

    def runner_alive(self, _name):
        """The next answer in alive."""
        self.events.append("alive?")
        return next_answer(self.alive)

    def stop(self, _name, **_kwargs):
        """Records the stop, as a slot's thread stops its VM once it has drained."""
        self.events.append("stop")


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
    return Slot("mac-1", SimpleNamespace(runner_prefix="mac"), multipass, github, threading.Event())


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
    assert "hyper-v?" not in events, "only on Windows is Hyper-V asked"
    assert "can't tell whether runner 7 still runs" in caplog.text


@pytest.mark.parametrize(
    "states, hyperv_states, expected",
    [
        (["Unknown"], ["Off"], ["runner", "hyper-v?", "delete"]),
        (["Unknown", "Running"], ["Running"], ["runner", "hyper-v?", "alive?", "follow", "alive?", "delete"]),
    ],
)
def test_vm_multipass_cant_say_about(states, hyperv_states, expected):
    """
    Windows: when multipass can't say how the VM is (Unknown, as a recovery can leave it), Hyper-V is asked. A VM that
    is off runs no runner; one that isn't is asked again, through multipass, until it can answer.
    """
    events: list = []
    multipass = FakeMultipass(events, alive=[True, False], states=states)
    multipass.hyperv, multipass.hyperv_states = True, hyperv_states
    make_slot(multipass, FakeGitHub(events)).serve_one_job()
    assert events == expected


@pytest.mark.parametrize(
    "hyperv_states, expected, logged",
    [
        (["Off"], ["runner", "hyper-v?", "delete"], ""),
        (
            ["Running"],
            ["runner", "hyper-v?", "alive?", "follow", "alive?", "delete"],
            "list timed out; Hyper-V says mac-1 is Running",
        ),
        (
            [MultipassError("Hyper-V can't say how mac-1 is")],
            ["runner", "hyper-v?", "alive?", "follow", "alive?", "delete"],
            "list timed out; Hyper-V can't say how mac-1 is",
        ),
    ],
)
def test_vm_multipass_list_fails_for(caplog, hyperv_states, expected, logged):
    """
    Windows: when multipass list fails (as it does every time after a recovery that couldn't start multipassd again),
    Hyper-V is asked, as for an Unknown VM. A VM that is off runs no runner. Anything else Hyper-V says, or a Hyper-V
    that can't say either, decides nothing: the slot asks again, through multipass, until it can answer.
    """
    events: list = []
    multipass = FakeMultipass(events, alive=[True, False], states=[MultipassError("list timed out")])
    multipass.hyperv, multipass.hyperv_states = True, hyperv_states
    make_slot(multipass, FakeGitHub(events)).serve_one_job()
    assert events == expected
    assert logged in caplog.text


def test_drain_ends_a_slot_whose_vm_is_off_while_multipass_list_fails(monkeypatch):
    """
    Windows: a recovery turned the slot's VM off during a job, and couldn't start multipassd again, so multipass list
    fails every time. The first signal's drain doesn't release the runner, which GitHub still says is busy, but the
    slot still ends without a second signal: Hyper-V says the VM is off, so the runner is gone, and is deregistered.
    """
    monkeypatch.setattr(runnerd, "SLOT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runnerd, "DRAIN_POLL_SECONDS", 0.01)
    events: list = []
    draining = threading.Event()
    multipass = FakeMultipass(events, alive=[])
    multipass.hyperv, multipass.hyperv_states = True, ["Off"]
    github = FakeGitHub(events, busy=True)
    asked = threading.Event()

    def busy(runner_id):
        answer = FakeGitHub.busy(github, runner_id)
        asked.set()
        return answer

    def session_until_the_drain_asked(_name, _jit_config):
        # The runner's session, which the recovery ends once the drain has asked GitHub about the runner.
        events.append("runner")
        asked.wait(5)
        return FakeProcess(["Running job: test"], 255)

    def list_fails(_name):
        raise MultipassError("multipass list timed out")

    github.busy = busy
    multipass.runner, multipass.state = session_until_the_drain_asked, list_fails
    config = SimpleNamespace(require_ac_power=False, runner_prefix="windows")
    slot = Slot("windows-1", config, multipass, github, draining)
    slot.reset = lambda: events.append("reset")
    pool = Pool(config, [slot], draining)
    result: dict = {}
    serving = threading.Thread(target=lambda: result.update(code=pool.serve()), daemon=True)
    try:
        serving.start()
        deadline = time.monotonic() + 5
        while "runner" not in events and time.monotonic() < deadline:
            time.sleep(0.01)
        pool.on_signal(signal.SIGTERM, None)
        serving.join(timeout=5)
        assert not serving.is_alive(), "the drain waited for a second signal"
        assert not slot.killed.is_set()
    finally:
        slot.kill()
        pool.close()
    assert result == {"code": 0}
    assert len(pool.signals) == 1
    assert slot.ended_cleanly
    assert events == ["reset", "runner", "busy?", "hyper-v?", "delete", "stop"]


def test_after_a_recovery_the_slot_asks_the_vm(cli):
    """
    A recovery that turned the slot's VM off decides nothing about its runner by itself. Afterwards, when the runner's
    session drops, the slot asks the VM as it is then, and follows a runner it says still runs.
    """
    cli.powershell = lambda script: subprocess.CompletedProcess([], 0, "off\n" if "Stop-VM" in script else "", "")
    multipass = Multipass("multipass", recover_slots=["mac-1"])
    multipass.hyperv = True
    multipass.recover()
    cli.instances = {"mac-1": "Running"}
    cli.exec_stdout = "alive\n"
    slot = make_slot(multipass, FakeGitHub([]))
    assert slot._runner_still_runs(7) is True  # pylint: disable=protected-access


def test_hyperv_state(cli):
    """hyperv_state() is Get-VM's State; a PowerShell that can't say is a MultipassError, which the slot retries."""
    multipass = Multipass("multipass")
    cli.powershell = lambda script: subprocess.CompletedProcess([], 0, "Off\r\n", "")
    assert multipass.hyperv_state("windows-1") == "Off"
    assert "Get-VM -Name 'windows-1'" in cli.scripts[-1]
    cli.powershell = lambda script: subprocess.CompletedProcess(
        [], 1, "", "Hyper-V was unable to find a virtual machine"
    )
    with pytest.raises(MultipassError, match="unable to find"):
        multipass.hyperv_state("windows-1")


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


def test_sessions_run_the_script(cli, monkeypatch):
    """
    runner() runs the script's run mode with the JIT configuration and the slot's boot ID, follow() its follow mode,
    both as runner.
    """
    started = []
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or FakeProcess([], 0))
    cli.exec_stdout = "0f6c1b7e-3a52-4d8e-9a1c-5b7d2e4f6a80\n"
    multipass = Multipass("multipass")
    multipass.runner("mac-1", "encoded-jit-config")
    multipass.follow("mac-1")
    prefix = ["multipass", "exec", "mac-1", "--", "sudo", "-u", "runner", "-H", "bash", "/tmp/runner.sh"]
    assert started == [
        prefix + ["run", "encoded-jit-config", "0f6c1b7e-3a52-4d8e-9a1c-5b7d2e4f6a80"],
        prefix + ["follow"],
    ]


def running_session() -> FakeProcess:
    """
    :return: a multipass exec session that is still running.
    """
    session = FakeProcess([], 0)
    session.poll = lambda: None
    return session


@pytest.mark.parametrize("after_off", ["exits", "hangs"])
def test_recovery_turns_each_vm_off_and_ends_its_sessions(cli, caplog, after_off):
    """
    recover() turns each slot's VM off, takes a VM as off once its script says so, even if PowerShell then hangs, and
    ends that slot's sessions, also when the service then fails to start.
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
    multipass.recover()
    assert all(session.killed for slot_sessions in sessions.values() for session in slot_sessions)
    assert [message for message in caplog.messages if "not confirmed off" in message] == ["windows-2 not confirmed off"]
    assert "restarting multipassd failed (exit None): took over 120 s" in caplog.text
    assert ["Stop-Process" in cli.scripts[0], "Start-Service" in cli.scripts[-1]] == [True, True]
    assert not cli.commands("list"), "multipassd isn't waited for when its service didn't start"


def test_no_session_starts_while_its_vm_is_turned_off(cli, monkeypatch):
    """
    A session to a slot can't start while a recovery turns its VM off: one that started before, even after the
    recovery began, is ended after the turn-off; one that waited for it starts after, to the VM as it is then, and is
    left alone.
    """
    opened = []
    monkeypatch.setattr(
        runnerd.subprocess, "Popen", lambda argv, **kwargs: opened.append(running_session()) or opened[-1]
    )
    multipass = Multipass("multipass", recover_slots=["windows-1"])
    waiting: dict = {}

    def answer(script: str) -> subprocess.CompletedProcess:
        if "Stop-Process" in script:
            # The recovery has begun; this VM's turn-off hasn't.
            multipass.follow("windows-1")
        if "Stop-VM" in script:
            # The turn-off is under way: a session that starts now waits for it.
            waiting["thread"] = threading.Thread(target=multipass.follow, args=("windows-1",))
            waiting["thread"].start()
            time.sleep(0.2)
            waiting["opened while off"] = len(opened)
            return subprocess.CompletedProcess([], 0, "off\n", "")
        return subprocess.CompletedProcess([], 0, "", "")

    cli.powershell = answer
    multipass.recover()
    waiting["thread"].join(5)
    assert waiting["opened while off"] == 1, "the second session didn't start while the VM was turned off"
    assert [session.killed for session in opened] == [True, False]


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
