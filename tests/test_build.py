"""
Tests for build on Linux: a slot whose launch hangs is looked into, deleted, and launched again at once, in its own
thread; a second hang fails the build and names the slot; a launch that fails isn't retried. On Mac and Windows a hang
is a failure like any other, as before.

These tests stand in for multipass (FakeMultipassCLI, with FakeSlots behind its launch and exec), for ps and journalctl,
and for the clock: time passes only as the fake commands take it, so no test waits.
"""

import logging
import math
from typing import Callable, Dict, List, Optional, Tuple

import pytest
from conftest import FakeMultipassCLI

import runnerd
from runnerd import (
    BUILD_LIST_SECONDS,
    BUILD_SNAPSHOT_SECONDS,
    BUILD_STOP_SECONDS,
    DIAGNOSE_SECONDS,
    LAUNCH_BUDGET_SECONDS,
    LAUNCH_REPORT_SECONDS,
    LAUNCH_STEP_SECONDS,
    LAUNCH_TIMEOUT_SECONDS,
    MULTIPASS_TIMEOUT_SECONDS,
    PURGE_SECONDS,
    RETRY_BUDGET_SECONDS,
    SNAPSHOT_TIMEOUT_SECONDS,
    STOP_TIMEOUT_SECONDS,
    Build,
    Config,
    Multipass,
    build,
)

# A command's exit code, standard output and standard error.
Answer = Tuple[int, str, str]
PS = "/usr/bin/ps"
JOURNALCTL = "/usr/bin/journalctl"
QEMU = "/snap/multipass/current/usr/bin/qemu-system-x86_64"
INSTANCES = "/var/snap/multipass/common/data/multipassd/vault/instances"


class FakeSlots:
    """
    What the slots' launches do, behind a FakeMultipassCLI. Each launch of a slot does what plan() lists for it, in
    order, and succeeds once the list is used up:

    - "hang": multipass launch doesn't return, and runnerd kills it at its timeout. The instance is left Starting.
    - "hang, no instance": the same, before multipassd has created the instance.
    - "multipass timeout": multipass gives up at its own --timeout, as it does: exit 5, "Timed out waiting for instance
      launch."
    - "fail": multipass launch fails at once.
    - "cloud-init hangs": the launch succeeds, and cloud-init's status --wait doesn't return.
    - "cloud-init fails": the launch succeeds, and cloud-init's status --wait exits 1, as for an error in base.yaml's
      setup, a wrong fingerprint on Docker's key among them.
    - "not ready": the launch and cloud-init succeed, and the ready marker isn't there.

    ps lists a qemu process for each instance, and multipassd's journal has a line about each, and one about mac-20.
    How long a command takes is the CLI's takes; seconds, a function of the command's argv, adds to it.
    """

    def __init__(self, cli: FakeMultipassCLI) -> None:
        """
        :param cli: the stand-in for multipass, whose launch, exec, ps and journalctl this answers.
        """
        self.cli = cli
        self.plans: Dict[str, List[str]] = {}
        # What each slot's latest launch does, from its plan.
        self.outcome: Dict[str, str] = {}
        self.seconds: Callable[[List[str]], float] = lambda _argv: 0.0
        cli.takes = self.takes
        cli.handlers["launch"] = self.launch
        cli.handlers["exec"] = self.exec
        cli.programs[PS] = self.ps
        cli.programs[JOURNALCTL] = self.journalctl

    def build(self, config_file: str, force: bool = False) -> int:
        """
        Builds the config's slots, as build does on Linux: every wait bounded, and a hang retried.

        :param config_file: the host's config.
        :param force: whether a slot that exists is deleted and built again.
        :return: build's exit code.
        """
        return Build(Config(config_file), Multipass("multipass"), force, True).run()

    def timeouts(self, word: str) -> List[float]:
        """
        :param word: a multipass command, such as stop.
        :return: the timeout of each of its calls, in order.
        """
        return [self.cli.options[number]["timeout"] for number, call in enumerate(self.cli.calls) if call[0] == word]

    def exec(self, args: List[str]) -> Answer:
        """
        multipass exec: cloud-init's status, and the ready marker, as the slot's latest launch left them.

        :param args: exec's arguments.
        :return: the exit code, standard output and standard error.
        """
        name, command = args[1], args[args.index("--") + 1 :]
        outcome = self.outcome.get(name, "ok")
        if command == ["cloud-init", "status", "--wait"]:
            return (1, "status: error\n", "") if outcome == "cloud-init fails" else (0, "status: done\n", "")
        if command == ["cloud-init", "status", "--long"]:
            return 0, "status: running\nextended_status: running\n", ""
        if command[:2] == ["test", "-f"]:
            return (1, "", "") if outcome == "not ready" else (0, "", "")
        return 0, "", ""

    def index(self, *call: str) -> int:
        """
        :param call: a multipass command and its arguments.
        :return: where the first such call is in the CLI's calls.
        """
        return self.cli.calls.index(list(call))

    def journalctl(self, _args: List[str]) -> Answer:
        """
        :return: multipassd's journal: a line about each instance, and one about mac-20.
        """
        lines = [f"{name}: process state changed to Starting" for name in sorted(self.cli.instances)]
        return 0, "\n".join(lines + ["mac-20: process state changed to Running"]) + "\n", ""

    def launch(self, args: List[str]) -> Answer:
        """
        multipass launch that returns, as takes() picked its outcome.

        :param args: launch's arguments.
        :return: the exit code, standard output and standard error.
        """
        name = args[args.index("--name") + 1]
        outcome = self.outcome[name]
        if outcome == "multipass timeout":
            self.cli.instances[name] = "Starting"
            return 5, "", "Timed out waiting for instance launch.\n"
        if outcome == "fail":
            return 2, "", 'launch failed: Remote "" is unknown or unreachable.\n'
        self.cli.instances[name] = "Running"
        return 0, "", ""

    def launches(self) -> List[str]:
        """
        :return: the slot of each launch, in order.
        """
        return [call[call.index("--name") + 1] for call in self.cli.commands("launch")]

    def plan(self, name: str, *outcomes: str) -> None:
        """
        :param name: the slot.
        :param outcomes: what its launches do, in order.
        """
        self.plans[name] = list(outcomes)

    def ps(self, _args: List[str]) -> Answer:
        """
        :return: ps -eo pid=,etime=,time=,args=: a qemu process for each instance, and init.
        """
        lines = [
            f"{2000 + number} 05:12 00:00:41 {QEMU} -name {name} -drive file={INSTANCES}/{name}/ubuntu.img"
            for number, name in enumerate(sorted(self.cli.instances))
        ]
        return 0, "\n".join(["1 1-02:03:04 00:00:09 /sbin/init"] + lines) + "\n", ""

    def takes(self, argv: List[str], _timeout: Optional[float]) -> float:
        """
        How long a command takes. A launch picks its outcome from the slot's plan here: a launch, or a cloud-init,
        that hangs takes forever. Anything else takes what seconds says.

        :param argv: the command.
        :return: its seconds.
        """
        args = argv[1:]
        if args[:1] == ["launch"]:
            name = args[args.index("--name") + 1]
            plan = self.plans.get(name, [])
            self.outcome[name] = plan.pop(0) if plan else "ok"
            if self.outcome[name] == "hang":
                self.cli.instances[name] = "Starting"
            if self.outcome[name] in ("hang", "hang, no instance"):
                return math.inf
        if args[:1] == ["exec"] and args[-1] == "--wait" and self.outcome.get(args[1]) == "cloud-init hangs":
            return math.inf
        return self.seconds(argv)


@pytest.fixture(name="slots")
def fixture_slots(cli: FakeMultipassCLI, monkeypatch: pytest.MonkeyPatch) -> FakeSlots:
    """
    :return: FakeSlots behind the cli fixture's stand-in for multipass, with runnerd's clock its clock.
    """
    monkeypatch.setattr(runnerd.time, "monotonic", lambda: cli.clock)
    return FakeSlots(cli)


@pytest.mark.parametrize("hang", ["hang", "multipass timeout", "cloud-init hangs"])
def test_a_hung_launch_is_launched_again_alone_once_the_others_have_launched(
    slots: FakeSlots,
    cli: FakeMultipassCLI,
    config_path: Callable[..., str],
    caplog: pytest.LogCaptureFixture,
    hang: str,
) -> None:
    """
    A slot whose launch hangs (runnerd kills it, multipass gives up at its own --timeout, or cloud-init never finishes)
    is looked into and deleted, and launched again with RETRY_BUDGET_SECONDS once the other slot has launched, and
    before it does anything more: alone, while no other slot launches or installs anything. Then both are built.
    """
    slots.plan("mac-2", hang)
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path()) == 0
    assert sorted(slots.launches()[:2]) == ["mac-1", "mac-2"]
    assert slots.launches()[2:] == ["mac-2"]
    second_launch = [number for number, call in enumerate(cli.calls) if call[0] == "launch" and "mac-2" in call][1]
    assert slots.index("delete", "--purge", "mac-2") < second_launch
    assert slots.index("exec", "mac-1", "--", "test", "-f", runnerd.READY_MARKER) < second_launch
    assert second_launch < slots.index("stop", "mac-1") < slots.index("snapshot", "mac-1", "--name", "clean")
    assert cli.options[second_launch]["timeout"] == RETRY_BUDGET_SECONDS
    assert cli.instances == {"mac-1": "Stopped", "mac-2": "Stopped"}
    assert "[mac-2] the launch hung" in caplog.text
    assert "launching mac-2 again, alone, now that the other slots have launched" in caplog.text


def test_slots_that_hung_together_are_launched_again_together(
    slots: FakeSlots, config_path: Callable[..., str]
) -> None:
    """Two slots whose launch hung are launched again together, once the third one has launched and before it stops."""
    slots.plan("mac-2", "hang")
    slots.plan("mac-3", "hang")
    assert slots.build(config_path(slots=3)) == 0
    assert sorted(slots.launches()[3:]) == ["mac-2", "mac-3"]
    launches = [number for number, call in enumerate(slots.cli.calls) if call[0] == "launch"]
    assert slots.index("exec", "mac-1", "--", "test", "-f", runnerd.READY_MARKER) < launches[3]
    assert launches[4] < slots.index("stop", "mac-1")


def test_a_second_hang_fails_the_build_and_names_the_slot(
    slots: FakeSlots, cli: FakeMultipassCLI, config_path: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    """
    A slot whose launch hangs again isn't launched a third time: build returns 1 and names it, and the slot is deleted,
    so that the next build doesn't take it for built. The build has failed then: the other slot, which has launched,
    is deleted unbuilt rather than finished, so that build exits at once, and the next build builds it again.
    """
    slots.plan("mac-2", "hang", "hang")
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path()) == 1
    assert slots.launches().count("mac-2") == 2
    assert sorted(cli.commands("delete")) == [["delete", "--purge", "mac-1"]] + [["delete", "--purge", "mac-2"]] * 2
    assert cli.commands("stop") == [] and cli.commands("snapshot") == []
    assert cli.instances == {}
    assert "[mac-2] the launch hung again" in caplog.text
    assert "[mac-1] not built: mac-2 hung twice, and the build fails at once: deleting it" in caplog.text
    assert "failed: mac-1, mac-2" in caplog.text


@pytest.mark.parametrize("force", [False, True])
def test_a_slot_that_hangs_twice_fails_within_25_minutes(slots, cli, config_path, caplog, force):
    """
    Every wait on a hung slot's way takes all of its bound: the list before the first launch takes all but a second
    of its time, and so does, with --force over the slot, its delete; both launches hang; every command that looks
    into the slot doesn't answer; and each delete after a hang takes all but a second of its time. build still fails
    within 25 minutes.
    """

    def seconds(argv: List[str]) -> float:
        looks_into = (
            argv in (["multipass", "list"], ["multipass", "info", "mac-1"])
            or argv[0] in (PS, JOURNALCTL)
            or argv[-1] == "--long"
        )
        if looks_into:
            return math.inf
        if argv[1:2] == ["list"]:
            return BUILD_LIST_SECONDS - 1
        return PURGE_SECONDS - 1 if argv[1:3] == ["delete", "--purge"] else 0.0

    if force:
        cli.instances["mac-1"] = "Stopped"
    slots.seconds = seconds
    slots.plan("mac-1", "hang", "hang")
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path(slots=1), force=force) == 1
    before = BUILD_LIST_SECONDS - 1 + (PURGE_SECONDS - 1 if force else 0)
    first = LAUNCH_BUDGET_SECONDS + 5 * DIAGNOSE_SECONDS + PURGE_SECONDS - 1
    second = RETRY_BUDGET_SECONDS + 5 * DIAGNOSE_SECONDS + PURGE_SECONDS - 1
    assert cli.clock == before + first + second
    assert cli.clock < 25 * 60
    assert slots.launches() == ["mac-1", "mac-1"]
    assert "[mac-1] multipass list: no answer in 15 s" in caplog.text
    assert "failed: mac-1" in caplog.text


def test_a_linux_build_bounds_every_wait(slots, cli, config_path):
    """
    With --force over slots that exist and one hang: each list gets BUILD_LIST_SECONDS, each delete PURGE_SECONDS,
    each stop BUILD_STOP_SECONDS, each snapshot BUILD_SNAPSHOT_SECONDS; the first launches LAUNCH_BUDGET_SECONDS and
    the second RETRY_BUDGET_SECONDS, multipass being told LAUNCH_REPORT_SECONDS less.
    """
    cli.instances.update({"mac-1": "Stopped", "mac-2": "Stopped"})
    slots.plan("mac-2", "hang")
    assert slots.build(config_path(), force=True) == 0
    assert {
        cli.options[number]["timeout"]
        for number, call in enumerate(cli.calls)
        if call[:3] == ["list", "--format", "json"]
    } == {BUILD_LIST_SECONDS}
    assert slots.timeouts("delete") == [PURGE_SECONDS] * 3
    assert slots.timeouts("stop") == [BUILD_STOP_SECONDS] * 2
    assert slots.timeouts("snapshot") == [BUILD_SNAPSHOT_SECONDS] * 2
    assert slots.timeouts("launch") == [LAUNCH_BUDGET_SECONDS] * 2 + [RETRY_BUDGET_SECONDS]
    told = [call[call.index("--timeout") + 1] for call in cli.commands("launch")]
    assert told == [str(LAUNCH_BUDGET_SECONDS - LAUNCH_REPORT_SECONDS)] * 2 + [
        str(RETRY_BUDGET_SECONDS - LAUNCH_REPORT_SECONDS)
    ]


def test_the_slots_beside_a_hung_one_stop_without_a_list(slots, cli, config_path):
    """
    A multipass list asks every running instance for its addresses, so beside a slot whose launch hangs it waits on
    that slot, and the lists of the slots that launched with it queue. A bounded build lists only before each slot's
    first launch, when nothing has hung yet: the slots beside the hung one stop with multipass stop alone.
    """
    slots.plan("mac-2", "hang")
    assert slots.build(config_path(slots=3)) == 0
    # One list per slot, before its first launch; none before a stop.
    lists = [call for call in cli.calls if call[:3] == ["list", "--format", "json"]]
    assert len(lists) == 3
    assert sorted(cli.commands("stop")) == [["stop", "mac-1"], ["stop", "mac-2"], ["stop", "mac-3"]]


@pytest.mark.parametrize(
    "launch_seconds, left", [(0, 480), (400, 80), (LAUNCH_BUDGET_SECONDS - 1, LAUNCH_STEP_SECONDS)]
)
def test_cloud_init_gets_what_is_left_of_the_budget(slots, cli, config_path, launch_seconds, left):
    """
    multipass launch is told to give up LAUNCH_REPORT_SECONDS before the budget runs out, and is killed when it does;
    cloud-init's status --wait and the ready check get what is left of it, at least LAUNCH_STEP_SECONDS.
    """
    slots.seconds = lambda argv: launch_seconds if argv[1] == "launch" else 0.0
    assert slots.build(config_path(slots=1)) == 0
    launch = cli.commands("launch")[0]
    assert launch[launch.index("--timeout") + 1] == str(LAUNCH_BUDGET_SECONDS - LAUNCH_REPORT_SECONDS)
    assert cli.options[slots.index(*launch)]["timeout"] == LAUNCH_BUDGET_SECONDS
    wait = slots.index("exec", "mac-1", "--", "cloud-init", "status", "--wait")
    ready = slots.index("exec", "mac-1", "--", "test", "-f", runnerd.READY_MARKER)
    assert cli.options[wait]["timeout"] == left
    assert cli.options[ready]["timeout"] == left


@pytest.mark.parametrize("outcome", ["fail", "cloud-init fails", "not ready"])
def test_a_launch_that_fails_is_not_retried(slots, cli, config_path, caplog, outcome):
    """
    A launch that fails, rather than hangs (multipass refuses it, cloud-init fails, or the ready marker isn't there),
    fails the build as before: no second launch, no delete, nothing looked into.
    """
    slots.plan("mac-2", outcome)
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path()) == 1
    assert slots.launches().count("mac-2") == 1
    assert cli.commands("delete") == []
    assert cli.program_calls == []
    assert "[mac-2] build failed" in caplog.text
    assert "hung" not in caplog.text


def test_what_build_logs_about_a_hung_launch(slots, cli, config_path, caplog):
    """
    After a hang, the log has multipass list and info, the slot's qemu process, multipassd's journal about the slot
    (not about mac-1 or mac-20), and cloud-init's status in it; each command within DIAGNOSE_SECONDS.
    """
    slots.plan("mac-2", "hang")
    with caplog.at_level(logging.INFO, logger="runnerd"):
        slots.build(config_path())
    diagnosis = caplog.text.split("[mac-2] the launch hung", 1)[1].split("[mac-2] deleted", 1)[0]
    assert "[mac-2] multipass list (exit 0)" in diagnosis
    assert "[mac-2] multipass info mac-2 (exit 0)" in diagnosis
    assert f"{INSTANCES}/mac-2/" in diagnosis
    assert f"{INSTANCES}/mac-1/" not in diagnosis
    assert "mac-2: process state changed to Starting" in diagnosis
    assert "mac-1: process state" not in diagnosis
    assert "mac-20: process state" not in diagnosis
    assert "[mac-2] cloud-init in it (exit 0)" in diagnosis
    assert "status: running" in diagnosis
    assert [JOURNALCTL, "--unit", "snap.multipass.multipassd"] == cli.program_calls[1][:3]
    assert all(
        cli.options[number]["timeout"] == DIAGNOSE_SECONDS
        for number, call in enumerate(cli.calls)
        if call[:1] == ["info"] or call == ["list"] or call[-1] == "--long"
    )


@pytest.mark.parametrize("program", [PS, JOURNALCTL])
def test_a_program_the_diagnosis_cant_run_is_logged_and_the_slot_still_built(slots, cli, config_path, caplog, program):
    """
    ps or journalctl missing: the log says so, the rest of the diagnosis is there, and the slot is still deleted and
    built again.
    """

    def missing(_args: List[str]) -> Answer:
        raise FileNotFoundError(2, "No such file or directory", program)

    cli.programs[program] = missing
    slots.plan("mac-2", "hang")
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path()) == 0
    assert f"could not run {program}" in caplog.text
    assert "[mac-2] multipass info mac-2 (exit 0)" in caplog.text
    assert "[mac-2] cloud-init in it (exit 0)" in caplog.text
    assert slots.index("delete", "--purge", "mac-2") >= 0
    assert slots.launches().count("mac-2") == 2


def test_a_delete_that_hangs_leaves_the_slot_named_and_not_built_again(slots, cli, config_path, caplog):
    """
    A delete --purge that doesn't finish in PURGE_SECONDS: the log says the slot may be half-deleted, and what to run;
    the slot isn't launched again.
    """
    slots.plan("mac-2", "hang")
    cli.hanging.add("delete")
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path()) == 1
    assert slots.launches().count("mac-2") == 1
    assert cli.options[slots.index("delete", "--purge", "mac-2")]["timeout"] == PURGE_SECONDS
    assert "[mac-2] multipass delete --purge took over 120 s: it may be left half-deleted" in caplog.text
    assert "delete it (multipass delete --purge mac-2) before the next build" in caplog.text
    assert "failed: mac-2" in caplog.text


def test_a_delete_that_fails_for_a_slot_never_created_is_no_failure(slots, cli, config_path, caplog):
    """A launch can hang before multipassd creates the instance: delete fails, list doesn't have it, and it's built."""
    slots.plan("mac-2", "hang, no instance")
    cli.failures["delete"] = (2, 'delete failed: instance "mac-2" does not exist')
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path()) == 0
    assert slots.launches().count("mac-2") == 2
    assert "[mac-2] there was no instance to delete" in caplog.text


def test_a_delete_that_fails_with_the_slot_still_there_is_named(slots, cli, config_path, caplog):
    """A delete that fails while the slot is still there: the log says so and what to run; it isn't built again."""
    slots.plan("mac-2", "hang")
    cli.failures["delete"] = (1, "delete failed: the instance is busy")
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path()) == 1
    assert slots.launches().count("mac-2") == 1
    assert "it's still there (Starting)" in caplog.text
    assert "delete it (multipass delete --purge mac-2) before the next build" in caplog.text


def test_a_delete_that_fails_when_list_cant_answer_is_named(slots, cli, config_path, caplog):
    """A delete that fails, and a list that then doesn't answer: the slot may be half-deleted, and the log says so."""
    slots.plan("mac-1", "hang")
    cli.failures["delete"] = (1, "delete failed: the instance is busy")
    # One slot: no other slot's list comes after the delete.
    slots.seconds = lambda argv: math.inf if cli.commands("delete") and argv[1:2] == ["list"] else 0.0
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path(slots=1)) == 1
    assert slots.launches() == ["mac-1"]
    assert cli.options[-1]["timeout"] == DIAGNOSE_SECONDS
    assert "multipass list can't say whether it's gone: it may be left half-deleted" in caplog.text
    assert "delete it (multipass delete --purge mac-1) before the next build" in caplog.text


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_build_on_mac_and_windows_is_as_before(slots, cli, config_path, monkeypatch, platform, force):
    """
    On Mac and Windows, every command has the time it had before: multipass launch and cloud-init
    LAUNCH_TIMEOUT_SECONDS, a list MULTIPASS_TIMEOUT_SECONDS, a stop STOP_TIMEOUT_SECONDS, a snapshot
    SNAPSHOT_TIMEOUT_SECONDS, and --force's delete a list and 600 s. A hang is a failure: the slot isn't looked into,
    deleted, or launched again.
    """
    monkeypatch.setattr(runnerd.sys, "platform", platform)
    if force:
        cli.instances.update({"mac-1": "Stopped", "mac-2": "Stopped"})
    slots.plan("mac-2", "hang")
    assert build(Config(config_path()), Multipass("multipass"), force) == 1
    assert slots.launches().count("mac-2") == 1
    assert cli.program_calls == []
    launch = cli.commands("launch")[0]
    assert launch[launch.index("--timeout") + 1] == str(LAUNCH_TIMEOUT_SECONDS)
    assert set(slots.timeouts("launch")) == {LAUNCH_TIMEOUT_SECONDS + 60}
    assert cli.options[slots.index("exec", "mac-1", "--", "cloud-init", "status", "--wait")]["timeout"] == 1800
    assert set(slots.timeouts("list")) == {MULTIPASS_TIMEOUT_SECONDS}
    assert slots.timeouts("stop") == [STOP_TIMEOUT_SECONDS]
    assert slots.timeouts("snapshot") == [SNAPSHOT_TIMEOUT_SECONDS]
    assert slots.timeouts("delete") == ([600, 600] if force else [])
    assert cli.instances["mac-2"] == "Starting"


def test_build_on_linux_retries_a_hang(slots, config_path, monkeypatch):
    """On Linux, build gives each launch LAUNCH_BUDGET_SECONDS, and builds a slot whose launch hung again."""
    monkeypatch.setattr(runnerd.sys, "platform", "linux")
    slots.plan("mac-2", "hang")
    assert build(Config(config_path()), Multipass("multipass"), False) == 0
    assert slots.launches().count("mac-2") == 2
