"""
Tests for a slot whose VM has booted since its runner started: the runner is gone, and the slot restores.

A multipassd recovery on Windows turns the slots' VMs off. Whatever brings a VM back up, its runner doesn't survive the
boot, and neither does the runner's script, which is in /tmp. A slot that can't be asked still waits and asks again.

These tests stand in for multipass (FakeMultipassCLI, with a FakeVM behind its exec and transfer) and for GitHub.
"""

import json
import logging
import subprocess
import threading
from types import SimpleNamespace
from typing import Callable, Iterator, List, Optional, Tuple

import pytest
from conftest import FakeMultipassCLI

import runnerd
from runnerd import BOOT_ID_PATH, RUNNER_SCRIPT_PATH, Multipass, MultipassError, Slot

SLOT = "windows-1"
BOOT_BEFORE = "0f6c1b7e-3a52-4d8e-9a1c-5b7d2e4f6a80"
BOOT_AFTER = "8d3e0a51-7c2b-4f69-b1e4-0a9c3d5e7f12"
ALIVE = ["sudo", "-u", "runner", "-H", "bash", RUNNER_SCRIPT_PATH, "alive"]

# A multipass command's exit code, standard output and standard error; and a FakeMultipassCLI handler, which answers
# a command from its arguments.
Answer = Tuple[int, str, str]
Handler = Callable[[List[str]], Answer]


class FakeVM:
    """
    A slot's VM as multipass exec and transfer find it: the boot it's in, whether the runner's script is in /tmp, and
    whether the runner runs. A boot empties /tmp and ends the runner. calls records what runnerd asks of it, in order.
    """

    def __init__(self) -> None:
        self.boot_id = BOOT_BEFORE
        self.script = False
        self.runner = False
        self.calls: List[str] = []

    def exec(self, args: List[str]) -> Answer:
        """
        multipass exec: reads the boot ID, or runs the script's alive mode as runner, as the slot would answer.

        :param args: exec's arguments.
        :return: the exit code, standard output and standard error.
        """
        command = args[args.index("--") + 1 :]
        if command == ["cat", BOOT_ID_PATH]:
            self.calls.append("boot ID?")
            return 0, self.boot_id + "\n", ""
        if command == ALIVE:
            self.calls.append("alive?")
            if not self.script:
                return 127, "", f"bash: {RUNNER_SCRIPT_PATH}: No such file or directory"
            return 0, "alive\n" if self.runner else "gone\n", ""
        raise AssertionError(f"runnerd ran {command} in the slot")

    def reboot(self) -> None:
        """The VM boots again: a new boot ID, an empty /tmp, and no runner."""
        self.boot_id, self.script, self.runner = BOOT_AFTER, False, False

    def transfer(self, args: List[str]) -> Answer:
        """
        multipass transfer of the runner's script to /tmp.

        :param args: transfer's arguments.
        :return: success.
        """
        assert args[-1] == f"{SLOT}:{RUNNER_SCRIPT_PATH}"
        self.calls.append("transfer")
        self.script = True
        return 0, "", ""


class FakeSession:
    """A multipass exec session to the runner's script: its output, an iterable that can act as it's read; its exit."""

    def __init__(self, lines: Iterator[str], returncode: int) -> None:
        self.stdout = lines
        self.returncode = returncode
        self.ended = False
        self.killed = False

    def kill(self) -> None:
        """Records the kill, as recover() ends the session."""
        self.killed = True

    def poll(self) -> Optional[int]:
        """
        :return: None, running, until waited for; the exit code after.
        """
        return self.returncode if self.ended else None

    def terminate(self) -> None:
        """Records the end, as kill() ends the session."""
        self.killed = True

    def wait(self) -> int:
        """
        Ends the session.

        :return: its exit code.
        """
        self.ended = True
        return self.returncode


class FakeSessions:  # pylint: disable=too-few-public-methods
    """
    subprocess.Popen, for the runner's sessions. It answers as RUNNER_SCRIPT would (no script: bash exits 127; run in a
    boot other than the one runnerd gave: exit 3), and otherwise gives the session the test's function makes for the
    mode. run starts the runner first.
    """

    def __init__(self, vm: FakeVM, **sessions: Callable[[], FakeSession]) -> None:
        self.vm = vm
        self.sessions = sessions
        self.argvs: List[List[str]] = []

    def __call__(self, argv: List[str], **_kwargs: object) -> FakeSession:
        """
        subprocess.Popen.

        :param argv: the session's command: multipass exec, the script, its mode and the mode's arguments.
        :param _kwargs: Popen's options, which don't change the answer.
        :return: the session.
        """
        self.argvs.append(argv)
        mode = argv[argv.index(RUNNER_SCRIPT_PATH) + 1]
        self.vm.calls.append(mode)
        if not self.vm.script:
            return FakeSession(iter([f"bash: {RUNNER_SCRIPT_PATH}: No such file or directory\n"]), 127)
        if mode == "run":
            if argv[-1] != self.vm.boot_id:
                return FakeSession(iter(["not starting the runner\n"]), 3)
            self.vm.runner = True
        return self.sessions[mode]()


class FakeGitHub:
    """
    The GitHub methods a slot calls: runners 7604, 7605, ... in turn. Registering then_drain, if any, drains the slot,
    so that the runner never starts.
    """

    def __init__(self, draining: threading.Event, then_drain: Optional[int] = 7605) -> None:
        self.draining = draining
        self.then_drain = then_drain
        self.next_id = 7604
        self.events: List[str] = []

    def busy(self, _runner_id: int) -> bool:
        """
        :param _runner_id: the runner.
        :return: True, busy: the slot never releases it.
        """
        return True

    def delete(self, runner_id: int) -> bool:
        """
        Records the deregistration.

        :param runner_id: the runner.
        :return: True, deleted.
        """
        self.events.append(f"delete {runner_id}")
        return True

    def jit_config(self, _name: str) -> Tuple[int, str]:
        """
        Registers the next runner, and records it.

        :param _name: the runner's name.
        :return: its ID and its JIT configuration.
        """
        runner_id, self.next_id = self.next_id, self.next_id + 1
        self.events.append(f"register {runner_id}")
        if runner_id == self.then_drain:
            self.draining.set()
        return runner_id, "encoded-jit-config"


class Answers:
    """Answers to multipass commands, for FakeMultipassCLI.handlers."""

    @staticmethod
    def at_first(times: int, first: Handler, then: Handler) -> Handler:
        """
        A handler that answers as one handler the first few times, and as another after.

        :param times: how many calls get first's answer.
        :param first: the handler of the first calls.
        :param then: the handler of every call after.
        :return: the handler.
        """
        left = [times]

        def handle(args: List[str]) -> Answer:
            """
            :param args: the command's arguments.
            :return: first's answer while it has calls left, then's after.
            """
            if left[0]:
                left[0] -= 1
                return first(args)
            return then(args)

        return handle

    @staticmethod
    def hangs(args: List[str]) -> Answer:
        """
        A multipass command that times out, as one does when multipassd doesn't answer.

        :param args: the command's arguments.
        :raises subprocess.TimeoutExpired: always.
        """
        raise subprocess.TimeoutExpired(["multipass", *args], 120)

    @staticmethod
    def listing(state: str) -> Answer:
        """
        multipass list --format json's answer, with the slot in a state.

        :param state: the slot's state.
        :return: the answer.
        """
        return 0, json.dumps({"list": [{"name": SLOT, "state": state, "ipv4": [], "release": "24.04 LTS"}]}), ""


class Obstacles:
    """
    What keeps a slot from asking its VM whether the runner still runs, set up on the fake multipass and its VM once the
    runner has started.
    """

    @staticmethod
    def cant_read_the_boot_id(cli: FakeMultipassCLI, vm: FakeVM) -> None:
        """
        The VM has booted again, but multipass exec answers with something other than a boot ID.

        :param cli: the fake multipass.
        :param vm: its VM.
        """
        vm.reboot()
        cli.handlers["exec"] = lambda args: (0, "", "")

    @staticmethod
    def exec_fails(cli: FakeMultipassCLI, vm: FakeVM) -> None:
        """
        The VM has booted again, but multipass exec fails.

        :param cli: the fake multipass.
        :param vm: its VM.
        """
        vm.reboot()
        cli.failures["exec"] = (2, "exec failed: ssh connection failed")

    @staticmethod
    def exec_fails_twice(cli: FakeMultipassCLI, vm: FakeVM) -> None:
        """
        multipass exec fails twice, then works.

        :param cli: the fake multipass.
        :param vm: its VM.
        """
        cli.handlers["exec"] = Answers.at_first(
            2, lambda args: (255, "", "exec failed: ssh connection failed"), vm.exec
        )

    @staticmethod
    def list_hangs(cli: FakeMultipassCLI, _vm: FakeVM) -> None:
        """
        multipass list times out twice, as it does when multipassd doesn't answer, then says the VM is Running.

        :param cli: the fake multipass.
        :param _vm: its VM, unchanged.
        """
        cli.handlers["list"] = Answers.at_first(2, Answers.hangs, lambda args: Answers.listing("Running"))

    @staticmethod
    def multipassd_doesnt_answer(cli: FakeMultipassCLI, vm: FakeVM) -> None:
        """
        The VM has booted again, but multipass exec times out.

        :param cli: the fake multipass.
        :param vm: its VM.
        """
        vm.reboot()
        cli.hanging.add("exec")

    @staticmethod
    def pgrep_fails(cli: FakeMultipassCLI, vm: FakeVM) -> None:
        """
        The same boot, but pgrep fails in the script's alive mode: it exits 1, and says nothing on standard output.

        :param cli: the fake multipass.
        :param vm: its VM.
        """
        exec_in_vm = vm.exec
        cli.handlers["exec"] = lambda args: (1, "", "pgrep exited 3") if args[-1] == "alive" else exec_in_vm(args)

    @staticmethod
    def script_removed(_cli: FakeMultipassCLI, vm: FakeVM) -> None:
        """
        The same boot, but something other than a boot removed the script (a job can, with sudo).

        :param _cli: the fake multipass, unchanged.
        :param vm: its VM.
        """
        vm.script = False

    @staticmethod
    def starting(cli: FakeMultipassCLI, _vm: FakeVM) -> None:
        """
        multipass says the VM is Starting twice, then Running.

        :param cli: the fake multipass.
        :param _vm: its VM, unchanged.
        """
        cli.handlers["list"] = Answers.at_first(
            2, lambda args: Answers.listing("Starting"), lambda args: Answers.listing("Running")
        )

    @staticmethod
    def unknown(cli: FakeMultipassCLI, _vm: FakeVM) -> None:
        """
        multipass says the VM is Unknown twice, as a recovery can leave it, then Running.

        :param cli: the fake multipass.
        :param _vm: its VM, unchanged.
        """
        cli.handlers["list"] = Answers.at_first(
            2, lambda args: Answers.listing("Unknown"), lambda args: Answers.listing("Running")
        )


class Slots:
    """Slots on the fakes, and how a test runs them."""

    @staticmethod
    def finishes(target: Callable[[], None], slot: Slot) -> bool:
        """
        Runs target in a thread for up to 5 s. A slot that is still waiting by then is killed, so that the test ends.

        :param target: what to run: the slot's run() or serve_one_job().
        :param slot: the slot, to kill.
        :return: whether target finished on its own.
        """
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(5)
        finished = not thread.is_alive()
        if not finished:
            slot.kill()
            thread.join(5)
        return finished

    @staticmethod
    def make(multipass: Multipass, github: FakeGitHub) -> Slot:
        """
        A slot named SLOT on the fakes, draining with github's draining. Its reset() only records itself.

        :param multipass: the slot's Multipass.
        :param github: the fake GitHub, whose events get the slot's resets.
        :return: the slot.
        """
        config = SimpleNamespace(require_ac_power=False, runner_prefix=SLOT.rpartition("-")[0])
        slot = Slot(SLOT, config, multipass, github, github.draining)
        slot.reset = lambda: github.events.append("reset")
        return slot


@pytest.fixture(name="vm")
def fixture_vm(cli: FakeMultipassCLI, monkeypatch: pytest.MonkeyPatch) -> FakeVM:
    """
    A FakeVM behind the fake multipass's exec and transfer, its instance Running; and a slot that asks again after
    0.05 s instead of a minute.

    :param cli: the fake multipass.
    :param monkeypatch: for RETRY_SECONDS.
    :return: the VM.
    """
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 0.05)
    vm = FakeVM()
    cli.instances = {SLOT: "Running"}
    cli.handlers.update(exec=vm.exec, transfer=vm.transfer)
    return vm


def test_recovery_while_a_runner_waits_restores_the_slot(cli, vm, monkeypatch, caplog):
    """
    The issue's case. A runner waits for a job when a recovery turns its slot's VM off. The VM comes back up without
    the runner, and without the script, which was in /tmp. The slot doesn't wait to be told: the VM has booted since
    the runner started, so the runner is gone. The slot deregisters it, restores, and registers a new runner.
    """
    caplog.set_level(logging.INFO, logger="runnerd")

    def powershell(script: str) -> subprocess.CompletedProcess:
        """
        :param script: a PowerShell script of the recovery's.
        :return: its answer; Stop-VM's says the VM is off, and the VM has booted again by the time the slot asks.
        """
        if "Stop-VM" in script:
            # Turned off; by the time the slot asks, something has booted it again.
            vm.reboot()
            return subprocess.CompletedProcess([], 0, "off\r\n", "")
        return subprocess.CompletedProcess([], 0, "", "")

    cli.powershell = powershell
    multipass = Multipass("multipass", recover_slots=[SLOT])
    multipass.hyperv = True

    def waits_for_a_job() -> Iterator[str]:
        """
        :return: the runner's session's output, read while the runner waits for a job and a recovery ends the session.
        """
        yield "Listening for Jobs\n"
        multipass.recover()

    sessions = FakeSessions(vm, run=lambda: FakeSession(waits_for_a_job(), 255))
    monkeypatch.setattr(runnerd.subprocess, "Popen", sessions)
    github = FakeGitHub(threading.Event())
    slot = Slots.make(multipass, github)
    assert Slots.finishes(slot.run, slot), "the slot waits for an answer about a runner that can't be there"
    assert vm.calls == ["boot ID?", "transfer", "run", "boot ID?"]
    assert github.events == ["reset", "register 7604", "delete 7604", "reset", "register 7605", "delete 7605"]
    assert slot.ended_cleanly
    assert "has booted since its runner started" in caplog.text
    assert "can't tell" not in caplog.text


@pytest.mark.parametrize("script_left", [False, True])
def test_vm_that_has_booted_since_has_no_runner(cli, vm, monkeypatch, script_left):
    """
    Whatever booted the VM again (a recovery, multipassd, multipass exec, a job), the runner didn't survive it: the
    slot answers gone from the boot ID alone, whether /tmp still holds the script or not, without running the script.
    """
    monkeypatch.setattr(runnerd.subprocess, "Popen", FakeSessions(vm, run=lambda: FakeSession(iter([]), 255)))
    multipass = Multipass("multipass")
    multipass.runner(SLOT, "encoded-jit-config")
    vm.reboot()
    vm.script = script_left
    assert multipass.runner_alive(SLOT) is False
    assert vm.calls == ["boot ID?", "transfer", "run", "boot ID?"]
    assert len(cli.commands("exec")) == 2


def test_runner_starts_in_the_boot_runnerd_read(cli, vm, monkeypatch):
    """
    runner() reads the slot's boot ID before it sends the script, and gives it to the script's run mode, which starts
    the runner only in that boot.
    """
    sessions = FakeSessions(vm, run=lambda: FakeSession(iter([]), 0))
    monkeypatch.setattr(runnerd.subprocess, "Popen", sessions)
    Multipass("multipass").runner(SLOT, "encoded-jit-config")
    assert vm.calls == ["boot ID?", "transfer", "run"]
    assert sessions.argvs[0][-3:] == ["run", "encoded-jit-config", BOOT_BEFORE]
    assert cli.commands("exec")[0] == ["exec", SLOT, "--", "cat", BOOT_ID_PATH]
    assert vm.runner


@pytest.mark.parametrize("boot, exit_code", [("before the transfer", 3), ("after the transfer", 127)])
def test_slot_that_boots_as_the_runner_starts_runs_none(cli, vm, monkeypatch, boot, exit_code):
    """
    A slot that boots between runner()'s reading its boot ID and the session's start runs no runner: a script sent
    after the boot doesn't start one in a boot runnerd didn't read (exit 3), and a boot after the script was sent
    emptied /tmp of it (bash exits 127). Either way the slot answers gone.
    """
    monkeypatch.setattr(runnerd.subprocess, "Popen", FakeSessions(vm))

    def transfer(args: List[str]) -> Answer:
        """
        :param args: transfer's arguments.
        :return: the VM's answer to the transfer, with the VM booting before or after it.
        """
        if boot == "before the transfer":
            vm.reboot()
        answer = vm.transfer(args)
        if boot == "after the transfer":
            vm.reboot()
        return answer

    cli.handlers["transfer"] = transfer
    multipass = Multipass("multipass")
    session = multipass.runner(SLOT, "encoded-jit-config")
    assert session.wait() == exit_code
    assert not vm.runner
    assert multipass.runner_alive(SLOT) is False


@pytest.mark.parametrize("answer", ["", "cat: /proc/sys/kernel/random/boot_id: Permission denied", "alive"])
def test_runner_doesnt_start_without_a_boot_id(cli, vm, monkeypatch, answer):
    """A slot that doesn't answer with a boot ID is a MultipassError, which the slot retries; nothing is sent or run."""
    sessions = FakeSessions(vm)
    monkeypatch.setattr(runnerd.subprocess, "Popen", sessions)
    cli.handlers["exec"] = lambda args: (0, answer, "")
    with pytest.raises(MultipassError, match="boot ID"):
        Multipass("multipass").runner(SLOT, "encoded-jit-config")
    assert not cli.commands("transfer")
    assert not sessions.argvs


@pytest.mark.parametrize(
    "obstacle, error",
    [
        (Obstacles.cant_read_the_boot_id, "boot ID"),
        (Obstacles.multipassd_doesnt_answer, "took over"),
        (Obstacles.exec_fails, "ssh connection failed"),
        (Obstacles.pgrep_fails, "pgrep exited 3"),
        (Obstacles.script_removed, "exited 127"),
    ],
)
def test_runner_alive_doesnt_guess(cli, vm, monkeypatch, obstacle, error):
    """
    A slot that can't be asked can't tell: runner_alive() raises, and the slot asks again, also when the VM has in fact
    booted again. Only a boot ID the slot reads out, different from the runner's, says the runner is gone.
    """
    monkeypatch.setattr(runnerd.subprocess, "Popen", FakeSessions(vm, run=lambda: FakeSession(iter([]), 255)))
    multipass = Multipass("multipass")
    multipass.runner(SLOT, "encoded-jit-config")
    obstacle(cli, vm)
    with pytest.raises(MultipassError, match=error):
        multipass.runner_alive(SLOT)


@pytest.mark.parametrize(
    "obstacle", [Obstacles.unknown, Obstacles.starting, Obstacles.list_hangs, Obstacles.exec_fails_twice]
)
def test_slot_waits_until_it_can_ask(cli, vm, monkeypatch, caplog, obstacle):
    """
    The VM has booted since the runner started, but the slot can't ask it yet: it waits and asks again, without
    asking the VM while multipass can't say that it's Running. Once it can ask, the boot ID says the runner is gone.
    """
    cli.powershell = lambda script: subprocess.CompletedProcess([], 0, "Running\r\n", "")
    multipass = Multipass("multipass")
    multipass.hyperv = True

    def recovered() -> Iterator[str]:
        """
        :return: the runner's session's output, read while the VM boots again and the obstacle comes up.
        """
        yield "Listening for Jobs\n"
        vm.reboot()
        obstacle(cli, vm)

    monkeypatch.setattr(runnerd.subprocess, "Popen", FakeSessions(vm, run=lambda: FakeSession(recovered(), 255)))
    github = FakeGitHub(threading.Event(), then_drain=None)
    slot = Slots.make(multipass, github)
    assert Slots.finishes(slot.serve_one_job, slot)
    waits = [message for message in caplog.messages if "can't tell whether runner 7604 still runs" in message]
    assert len(waits) == 2
    assert vm.calls[:3] == ["boot ID?", "transfer", "run"]
    assert vm.calls[-1] == "boot ID?"
    assert "alive?" not in vm.calls
    assert github.events == ["register 7604", "delete 7604"]


def test_dropped_session_in_the_same_boot_is_followed_again(vm, monkeypatch, caplog):
    """
    A session that drops while the runner runs, with the VM still in the boot the runner started in, is followed
    again ("following it again"), as before: the boot ID decides only that a runner is gone, never that it runs.
    """
    caplog.set_level(logging.INFO, logger="runnerd")

    def job_ends() -> Iterator[str]:
        """
        :return: the following session's output, read while the job, and with it the runner, ends.
        """
        yield "Job test completed with result: Succeeded\n"
        vm.runner = False

    sessions = FakeSessions(
        vm,
        run=lambda: FakeSession(iter(["Running job: test\n"]), 255),
        follow=lambda: FakeSession(job_ends(), 0),
    )
    monkeypatch.setattr(runnerd.subprocess, "Popen", sessions)
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 0)
    github = FakeGitHub(threading.Event(), then_drain=None)
    slot = Slots.make(Multipass("multipass"), github)
    assert Slots.finishes(slot.serve_one_job, slot)
    assert vm.calls == ["boot ID?", "transfer", "run", "boot ID?", "alive?", "follow", "boot ID?", "alive?"]
    assert github.events == ["register 7604", "delete 7604"]
    assert "the runner still runs: following it again" in caplog.text
    assert "Job test completed" in caplog.text
