"""
Tests for a pool's slot contents (SlotContents): the config's packages, apt repositories and images to pre-pull, as
Config checks them when it loads; and how build and a relaunch put them into a slot, with the fake multipass.

The script that installs them in the slot has its own tests, in test_slot_contents_script.py.
"""

import json
import logging
import math
import pathlib
import threading
from typing import Callable, List, Tuple

import pytest
from conftest import FakeMultipassCLI
from test_build import JOURNALCTL, PS, FakeSlots

import runnerd
from runnerd import (
    BUILD_LIST_SECONDS,
    BUILD_SNAPSHOT_SECONDS,
    BUILD_STOP_SECONDS,
    CONTENTS_PATH,
    CONTENTS_SCRIPT_PATH,
    CONTENTS_SECONDS,
    DIAGNOSE_SECONDS,
    LAUNCH_BUDGET_SECONDS,
    LAUNCH_STEP_SECONDS,
    LAUNCH_TIMEOUT_SECONDS,
    PURGE_SECONDS,
    RETRY_BUDGET_SECONDS,
    SLOT_CONTENTS_SCRIPT,
    Build,
    Config,
    Multipass,
    Slot,
    build,
)

# InfraHouse's release repository, as ec2.json names it.
RELEASE = {
    "name": "infrahouse-release",
    "url": "https://release-noble.infrahouse.com/",
    "suite": "noble",
    "components": ["main"],
    "key_url": "https://release-noble.infrahouse.com/DEB-GPG-KEY-release-noble.infrahouse.com",
    "key_fingerprint": "F251F649638B680236DCF9BB8FF1CE88CA0D5F6D",
}
# Contents with one of each, and values that look like nothing else in a multipass command.
CONTENTS = {
    "apt_repositories": [RELEASE],
    "packages": ["golang", "g++", "python3-virtualenv"],
    "prepull_images": ["postgres:18", "registry.example.com:5000/team/app@sha256:" + "0" * 64],
}


class Release:  # pylint: disable=too-few-public-methods
    """InfraHouse's release repository, as ec2.json names it, and the same with keys changed."""

    @staticmethod
    def changed(**changes: object) -> dict:
        """
        :param changes: keys to change in RELEASE; None removes one.
        :return: a repository, as the config has it.
        """
        return {key: value for key, value in {**RELEASE, **changes}.items() if value is not None}


def test_without_the_keys_nothing_is_added(config_path: Callable[..., str]) -> None:
    """A config that names no contents adds nothing to base.yaml's slot."""
    contents = Config(config_path()).contents
    assert contents.empty
    assert (contents.apt_repositories, contents.packages, contents.prepull_images) == ([], [], [])


def test_empty_lists_add_nothing(config_path: Callable[..., str]) -> None:
    """Empty lists are the same as no keys."""
    assert Config(config_path(apt_repositories=[], packages=[], prepull_images=[])).contents.empty


def test_each_key_is_read(config_path: Callable[..., str]) -> None:
    """Each key's values come through as the config has them; a fingerprint in lowercase is taken in uppercase."""
    lowercase = Release.changed(key_fingerprint=RELEASE["key_fingerprint"].lower())
    contents = Config(config_path(**{**CONTENTS, "apt_repositories": [lowercase]})).contents
    assert not contents.empty
    assert contents.packages == CONTENTS["packages"]
    assert contents.prepull_images == CONTENTS["prepull_images"]
    assert [entry._asdict() for entry in contents.apt_repositories] == [RELEASE]


@pytest.mark.parametrize(
    "fingerprint",
    [
        # A 64-hex-digit fingerprint: an OpenPGP v5 or v6 key's.
        "A" * 64,
        "0123456789abcdef0123456789ABCDEF01234567",
    ],
)
def test_full_fingerprints(config_path: Callable[..., str], fingerprint: str) -> None:
    """A full fingerprint is 40 hex digits, or 64 for the newer keys, in either case."""
    contents = Config(config_path(apt_repositories=[Release.changed(key_fingerprint=fingerprint)])).contents
    assert contents.apt_repositories[0].key_fingerprint == fingerprint.upper()


@pytest.mark.parametrize(
    "image",
    [
        "postgres",
        "postgres:18",
        "library/postgres:18.1-bookworm",
        "ghcr.io/infrahouse/some_tool:v1.2.3",
        "localhost:5000/a__b/c-d.e:TAG_1",
        "postgres@sha256:" + "a" * 64,
    ],
)
def test_image_references(config_path: Callable[..., str], image: str) -> None:
    """An image is a reference docker pull takes: a name, with a registry, a tag or a digest."""
    assert Config(config_path(prepull_images=[image])).contents.prepull_images == [image]


@pytest.mark.parametrize(
    "settings, message",
    [
        # The wrong type for a key.
        ({"packages": "golang"}, "packages is a list of Debian package names"),
        ({"packages": [7]}, "packages is a list of Debian package names"),
        ({"prepull_images": "postgres:18"}, "prepull_images is a list of images"),
        ({"prepull_images": [["postgres:18"]]}, "prepull_images is a list of images"),
        ({"apt_repositories": RELEASE}, "apt_repositories is a list of repositories"),
        ({"apt_repositories": ["https://release-noble.infrahouse.com/"]}, "apt_repositories is a list of repositories"),
        ({"apt_repositories": [Release.changed(components="main")]}, "components is a list"),
        ({"apt_repositories": [Release.changed(suite=["noble"])]}, "suite"),
        ({"apt_repositories": [Release.changed(key_fingerprint=None)]}, "missing key_fingerprint"),
        ({"apt_repositories": [Release.changed(keyring="/etc/apt/trusted.gpg")]}, "doesn't take: keyring"),
        # Package names: Debian's form, nothing a shell or apt would read as more.
        ({"packages": ["golang go"]}, "'golang go' isn't a Debian package name"),
        ({"packages": ["golang;reboot"]}, "isn't a Debian package name"),
        ({"packages": ["golang\nnodejs"]}, "isn't a Debian package name"),
        ({"packages": ["$(reboot)"]}, "isn't a Debian package name"),
        ({"packages": ["-oAPT::Get::AllowUnauthenticated=true"]}, "isn't a Debian package name"),
        ({"packages": ["Golang"]}, "isn't a Debian package name"),
        ({"packages": ["g"]}, "isn't a Debian package name"),
        # Images.
        ({"prepull_images": ["postgres:18\nalpine"]}, "isn't an image"),
        ({"prepull_images": ["postgres:18 alpine"]}, "isn't an image"),
        ({"prepull_images": ["postgres:`reboot`"]}, "isn't an image"),
        ({"prepull_images": ["--all-tags"]}, "isn't an image"),
        ({"prepull_images": ["a" * 256]}, "isn't an image"),
        # Fingerprints: the full one, nothing shorter.
        ({"apt_repositories": [Release.changed(key_fingerprint="8FF1CE88CA0D5F6D")]}, "isn't a full fingerprint"),
        ({"apt_repositories": [Release.changed(key_fingerprint="F251F649638B680236DCF9BB8FF1CE88CA0D5F6")]}, "full"),
        ({"apt_repositories": [Release.changed(key_fingerprint="G251F649638B680236DCF9BB8FF1CE88CA0D5F6D")]}, "full"),
        (
            {
                "apt_repositories": [
                    Release.changed(key_fingerprint="F251 F649 638B 6802 36DC F9BB 8FF1 CE88 CA0D 5F6D")
                ]
            },
            "full",
        ),
        # URLs: https, and nothing a sources file or a shell would read as more.
        ({"apt_repositories": [Release.changed(url="https://release-noble.infrahouse.com/'")]}, "isn't an https URL"),
        ({"apt_repositories": [Release.changed(url='https://release-noble.infrahouse.com/"')]}, "isn't an https URL"),
        ({"apt_repositories": [Release.changed(url="https://example.com/ noble main")]}, "isn't an https URL"),
        (
            {"apt_repositories": [Release.changed(url="https://example.com/\nURIs: https://evil.example.com/")]},
            "https URL",
        ),
        ({"apt_repositories": [Release.changed(url="http://release-noble.infrahouse.com/")]}, "isn't an https URL"),
        ({"apt_repositories": [Release.changed(url="https://user:pass@example.com/")]}, "isn't an https URL"),
        ({"apt_repositories": [Release.changed(key_url="https://example.com/key';reboot;'")]}, "isn't an https URL"),
        ({"apt_repositories": [Release.changed(key_url="https://example.com/$(reboot)")]}, "isn't an https URL"),
        # Suites, components and names.
        ({"apt_repositories": [Release.changed(suite="noble main")]}, "suite: 'noble main'"),
        ({"apt_repositories": [Release.changed(suite="./")]}, "suite: './'"),
        ({"apt_repositories": [Release.changed(components=[])]}, "components is a list"),
        ({"apt_repositories": [Release.changed(components=["main\nSigned-By: /etc/apt/trusted.gpg"])]}, "component"),
        ({"apt_repositories": [Release.changed(name="../trusted")]}, "name: '../trusted'"),
        ({"apt_repositories": [Release.changed(name="Infra House")]}, "name"),
        (
            {"apt_repositories": [Release.changed(), Release.changed(url="https://example.com/")]},
            "two repositories named",
        ),
    ],
)
def test_contents_rejects(config_path: Callable[..., str], settings: dict, message: str) -> None:
    """A value of the wrong type or form is refused when the config loads, as Config refuses its other keys."""
    with pytest.raises(ValueError, match=message):
        Config(config_path(**settings))


def test_the_document_holds_the_values_as_the_config_has_them(config_path: Callable[..., str]) -> None:
    """What goes to the slot is a JSON document of the values, the same as the config's keys."""
    document = Config(config_path(**CONTENTS)).contents.document()
    assert json.loads(document) == CONTENTS


@pytest.fixture(name="contents_cli")
def fixture_contents_cli(cli: FakeMultipassCLI) -> FakeMultipassCLI:
    """
    :return: the fake multipass, whose launch leaves the instance Running.
    """

    def launch(args: List[str]) -> Tuple[int, str, str]:
        """
        :param args: multipass launch's arguments.
        :return: success, the instance it names Running.
        """
        cli.instances[args[args.index("--name") + 1]] = "Running"
        return 0, "", ""

    cli.handlers["launch"] = launch
    return cli


class SlotCalls:
    """What the fake multipass was asked to do with the pool's contents."""

    # The contents' script, as runnerd runs it in a slot: after multipass exec <slot> --.
    SCRIPT = ["sudo", "python3", "-I", CONTENTS_SCRIPT_PATH, CONTENTS_PATH]

    @classmethod
    def script_runs(cls, cli: FakeMultipassCLI) -> List[int]:
        """
        :param cli: the fake multipass.
        :return: where in its calls the contents' script ran, in order.
        """
        return [number for number, call in enumerate(cli.calls) if call[0] == "exec" and call[3:] == cls.SCRIPT]

    @staticmethod
    def transfers(cli: FakeMultipassCLI, name: str) -> List[bytes]:
        """
        :param cli: the fake multipass.
        :param name: a slot.
        :return: what each multipass transfer to the slot sent on its standard input, in order.
        """
        return [
            cli.options[number]["input"]
            for number, call in enumerate(cli.calls)
            if call[0] == "transfer" and call[2].startswith(f"{name}:")
        ]


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_build_installs_the_contents_before_the_stop_and_the_snapshot(
    contents_cli: FakeMultipassCLI, config_path: Callable[..., str], monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """
    On every host, build sends the contents and the script into each slot, runs the script once the slot has launched,
    and only then stops the slot and snapshots it: the clean snapshot holds the contents.
    """
    monkeypatch.setattr(runnerd.sys, "platform", platform)
    cli = contents_cli
    assert build(Config(config_path(**CONTENTS)), Multipass("multipass"), False) == 0
    for name in ("mac-1", "mac-2"):
        sent = [cli.calls.index(["transfer", "-", f"{name}:{path}"]) for path in (CONTENTS_PATH, CONTENTS_SCRIPT_PATH)]
        ran = [number for number in SlotCalls.script_runs(cli) if cli.calls[number][1] == name]
        launched = cli.calls.index(next(call for call in cli.commands("launch") if name in call))
        ready = cli.calls.index(["exec", name, "--", "test", "-f", runnerd.READY_MARKER])
        stopped = cli.calls.index(["stop", name])
        snapshot = cli.calls.index(["snapshot", name, "--name", "clean"])
        assert len(ran) == 1
        assert launched < ready < min(sent) and max(sent) < ran[0] < stopped < snapshot
    assert cli.instances == {"mac-1": "Stopped", "mac-2": "Stopped"}


def test_what_reaches_the_slot_is_the_values_as_data(
    contents_cli: FakeMultipassCLI, config_path: Callable[..., str]
) -> None:
    """
    The values reach the slot as a JSON document on multipass transfer's standard input, with the script beside it.
    No value is in any multipass command's arguments: the script's command line is runnerd's own.
    """
    cli = contents_cli
    assert Build(Config(config_path(slots=1, **CONTENTS)), Multipass("multipass"), False, True).run() == 0
    assert SlotCalls.transfers(cli, "mac-1") == [json.dumps(CONTENTS).encode(), SLOT_CONTENTS_SCRIPT.encode()]
    values = CONTENTS["packages"] + CONTENTS["prepull_images"]
    values += [RELEASE[key] for key in ("name", "url", "key_url", "key_fingerprint")]
    assert not [(value, call) for call in cli.calls for value in values if any(value in arg for arg in call)]


def test_without_contents_nothing_is_sent(
    contents_cli: FakeMultipassCLI, config_path: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    """A config without contents builds as before: nothing is sent to the slot, and no script runs; the log says so."""
    cli = contents_cli
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert Build(Config(config_path()), Multipass("multipass"), False, True).run() == 0
    assert cli.commands("transfer") == []
    assert SlotCalls.script_runs(cli) == []
    assert "the config names no packages, apt repositories or images" in caplog.text


def test_relaunch_installs_the_contents_at_every_launch(
    contents_cli: FakeMultipassCLI, config_path: Callable[..., str]
) -> None:
    """With reset: relaunch, every launch for a job installs the contents too, after base.yaml's setup is ready."""
    cli = contents_cli
    cli.instances["mac-1"] = "Running"
    slot = Slot(
        "mac-1", Config(config_path(reset="relaunch", **CONTENTS)), Multipass("multipass"), None, threading.Event()
    )
    for _ in range(2):
        slot.reset()
    launches = [number for number, call in enumerate(cli.calls) if call[0] == "launch"]
    runs = SlotCalls.script_runs(cli)
    assert len(launches) == 2 and len(runs) == 2
    assert launches[0] < runs[0] < launches[1] < runs[1]
    assert SlotCalls.transfers(cli, "mac-1") == [json.dumps(CONTENTS).encode(), SLOT_CONTENTS_SCRIPT.encode()] * 2
    # What is left of LAUNCH_TIMEOUT_SECONDS after the transfers, in whole seconds: this test's clock is the real one.
    assert all(
        LAUNCH_TIMEOUT_SECONDS - 1 <= cli.options[number]["timeout"] <= LAUNCH_TIMEOUT_SECONDS for number in runs
    )


def test_a_relaunch_whose_contents_fail_is_a_failure_the_slot_retries(
    contents_cli: FakeMultipassCLI, config_path: Callable[..., str]
) -> None:
    """With reset: relaunch, contents that fail raise a MultipassError: the slot retries, as for any other."""
    cli = contents_cli
    cli.handlers["exec"] = lambda args: (
        (1, "", "runnerd-slot-contents: image postgres:18 didn't pull\n") if CONTENTS_PATH in args else (0, "", "")
    )
    slot = Slot(
        "mac-1", Config(config_path(reset="relaunch", **CONTENTS)), Multipass("multipass"), None, threading.Event()
    )
    with pytest.raises(runnerd.SlotContentsError, match="image postgres:18 didn't pull"):
        slot.reset()
    assert issubclass(runnerd.SlotContentsError, runnerd.MultipassError)
    assert not issubclass(runnerd.SlotContentsError, runnerd.MultipassTimeout)


@pytest.fixture(name="slots")
def fixture_slots(cli: FakeMultipassCLI, monkeypatch: pytest.MonkeyPatch) -> FakeSlots:
    """
    :return: FakeSlots behind the cli fixture's stand-in for multipass, with runnerd's clock its clock.
    """
    monkeypatch.setattr(runnerd.time, "monotonic", lambda: cli.clock)
    return FakeSlots(cli)


@pytest.mark.parametrize(
    "said",
    [
        "runnerd-slot-contents: package nosuchpackage: apt-get install failed (exit 100): "
        "E: Unable to locate package nosuchpackage",
        "runnerd-slot-contents: repository infrahouse-release: its key from "
        "https://release-noble.infrahouse.com/DEB-GPG-KEY-release-noble.infrahouse.com has fingerprint "
        "0000000000000000000000000000000000000000, not F251F649638B680236DCF9BB8FF1CE88CA0D5F6D",
        "runnerd-slot-contents: apt-get update failed for repository infrahouse-release "
        "(https://release-noble.infrahouse.com/)",
        "runnerd-slot-contents: image postgres:18 didn't pull (docker exited 1): manifest unknown",
    ],
)
def test_contents_that_fail_fail_that_slot_only_and_are_not_retried(
    slots: FakeSlots,
    cli: FakeMultipassCLI,
    config_path: Callable[..., str],
    caplog: pytest.LogCaptureFixture,
    said: str,
) -> None:
    """
    A failure in the contents fails that slot's build, and the log says what failed, as the script said it. It isn't a
    hang: the slot isn't looked into, deleted or launched again, and no snapshot is taken of it. The other slot is
    built.
    """
    exec_answer = slots.exec

    def contents_fail(args: List[str]) -> Tuple[int, str, str]:
        """
        :param args: multipass exec's arguments.
        :return: the script's failure in mac-2, as it says it; anything else as the slots answer it.
        """
        if args[1] == "mac-2" and args[3:] == SlotCalls.SCRIPT:
            return 1, "", f"Reading package lists...\n{said}\n"
        return exec_answer(args)

    cli.handlers["exec"] = contents_fail
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path(**CONTENTS)) == 1
    assert slots.launches() == ["mac-1", "mac-2"] or slots.launches() == ["mac-2", "mac-1"]
    assert cli.commands("delete") == []
    assert cli.program_calls == []
    assert cli.commands("snapshot") == [["snapshot", "mac-1", "--name", "clean"]]
    assert ["stop", "mac-2"] not in cli.calls
    assert f"[mac-2] build failed: the pool's contents failed (exit 1): {said}" in caplog.text
    assert "hung" not in caplog.text
    assert "failed: mac-2" in caplog.text


def test_contents_that_take_too_long_are_a_failure_not_a_hang(
    slots: FakeSlots, cli: FakeMultipassCLI, config_path: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    """
    Contents that take all of CONTENTS_SECONDS fail the slot: the log says how long they took, and the slot isn't taken
    for a hung launch: not looked into, deleted or launched again.
    """
    slots.seconds = lambda argv: math.inf if argv[-2:] == [CONTENTS_SCRIPT_PATH, CONTENTS_PATH] else 0.0
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path(slots=1, **CONTENTS)) == 1
    assert slots.launches() == ["mac-1"]
    assert cli.commands("delete") == []
    assert cli.program_calls == []
    assert cli.commands("snapshot") == []
    assert f"the pool's contents took over {CONTENTS_SECONDS} s" in caplog.text
    assert "hung" not in caplog.text
    assert cli.clock == CONTENTS_SECONDS


def test_the_contents_share_their_time(
    slots: FakeSlots, cli: FakeMultipassCLI, config_path: Callable[..., str]
) -> None:
    """
    The two transfers and the script share CONTENTS_SECONDS on Linux: a transfer gets at most 30 s, and the script what
    is left after them.
    """
    slots.seconds = lambda argv: 10.0 if argv[1] == "transfer" else 0.0
    assert slots.build(config_path(slots=1, **CONTENTS)) == 0
    sent = [number for number, call in enumerate(cli.calls) if call[0] == "transfer"]
    assert [cli.options[number]["timeout"] for number in sent] == [30, 30]
    assert [cli.options[number]["timeout"] for number in SlotCalls.script_runs(cli)] == [CONTENTS_SECONDS - 20]


@pytest.mark.usefixtures("slots")
@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_mac_and_windows_give_the_contents_a_launchs_time(
    cli: FakeMultipassCLI, config_path: Callable[..., str], monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """On Mac and Windows, where nothing else in a build is bounded, the contents get LAUNCH_TIMEOUT_SECONDS."""
    monkeypatch.setattr(runnerd.sys, "platform", platform)
    assert build(Config(config_path(slots=1, **CONTENTS)), Multipass("multipass"), False) == 0
    assert [cli.options[number]["timeout"] for number in SlotCalls.script_runs(cli)] == [LAUNCH_TIMEOUT_SECONDS]


def test_a_hung_slot_is_launched_again_before_any_slot_installs_its_contents(
    slots: FakeSlots, cli: FakeMultipassCLI, config_path: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    """
    The slot whose launch hung is launched again once the other slots have launched, and before any of them installs
    the contents: no other slot is launching or installing while it does. Then every launched slot installs them,
    stops, and is snapshotted.
    """
    slots.plan("mac-2", "hang")
    with caplog.at_level(logging.INFO, logger="runnerd"):
        assert slots.build(config_path(**CONTENTS)) == 0
    launches = [number for number, call in enumerate(cli.calls) if call[0] == "launch"]
    assert len(launches) == 3
    assert cli.calls[launches[2]][cli.calls[launches[2]].index("--name") + 1] == "mac-2"
    assert launches[2] < min(SlotCalls.script_runs(cli))
    assert len(SlotCalls.script_runs(cli)) == 2
    assert "launching mac-2 again, now that the other slots have launched" in caplog.text


class ClockAt(logging.Handler):
    """Records the fake clock when runnerd logs a message that holds a given text."""

    def __init__(self, cli: FakeMultipassCLI, text: str) -> None:
        super().__init__()
        self.cli = cli
        self.text = text
        self.seen: List[float] = []

    def emit(self, record: logging.LogRecord) -> None:
        if self.text in record.getMessage():
            self.seen.append(self.cli.clock)


def test_the_bounds_hold_with_contents_that_take_all_their_time(
    slots: FakeSlots, cli: FakeMultipassCLI, config_path: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    """
    The build's worst case, as Build's docstring and the README add it up, with --force over two slots that exist.
    mac-1: the list before its launch takes all but a second of its time, and so does its delete; both launches hang;
    every command that looks into it doesn't answer; each delete after a hang takes all but a second. mac-2: its
    contents, its stop and its snapshot each take all but a second of theirs. A slot that hangs twice is still logged as
    not built within 1260 s, whatever the contents take, and build returns within 2250 s.

    The fake clock adds up every command's time, where the slots' first commands in fact run at once: so only mac-1's
    list and delete before the first launch take time.
    """
    lists: List[List[str]] = []

    def seconds(argv: List[str]) -> float:
        args = argv[1:]
        if argv[0] in (PS, JOURNALCTL) or args in (["list"], ["info", "mac-1"]) or args[-1:] == ["--long"]:
            return math.inf
        if args == ["list", "--format", "json"]:
            lists.append(args)
            return BUILD_LIST_SECONDS - 1 if len(lists) == 1 else 0.0
        if args == ["delete", "--purge", "mac-1"]:
            return PURGE_SECONDS - 1
        if args[-2:] == [CONTENTS_SCRIPT_PATH, CONTENTS_PATH]:
            return CONTENTS_SECONDS - 1
        if args == ["stop", "mac-2"]:
            return BUILD_STOP_SECONDS - 1
        return BUILD_SNAPSHOT_SECONDS - 1 if args == ["snapshot", "mac-2", "--name", "clean"] else 0.0

    cli.instances.update({"mac-1": "Stopped", "mac-2": "Stopped"})
    slots.seconds = seconds
    slots.plan("mac-1", "hang", "hang")
    hung_again = ClockAt(cli, "the launch hung again")
    logging.getLogger("runnerd").addHandler(hung_again)
    try:
        with caplog.at_level(logging.INFO, logger="runnerd"):
            assert slots.build(config_path(**CONTENTS), force=True) == 1
    finally:
        logging.getLogger("runnerd").removeHandler(hung_again)
    before = BUILD_LIST_SECONDS - 1 + PURGE_SECONDS - 1
    first = LAUNCH_BUDGET_SECONDS + 5 * DIAGNOSE_SECONDS + PURGE_SECONDS - 1
    second = RETRY_BUDGET_SECONDS
    after_second = 5 * DIAGNOSE_SECONDS + PURGE_SECONDS - 1
    finish = CONTENTS_SECONDS - 1 + BUILD_STOP_SECONDS - 1 + BUILD_SNAPSHOT_SECONDS - 1
    assert hung_again.seen == [before + first + second]
    assert hung_again.seen[0] <= 1260
    assert cli.clock == before + first + second + after_second + finish
    assert cli.clock <= 2250
    assert "failed: mac-1" in caplog.text
    assert "[mac-2] built" in caplog.text


def test_the_bounds_in_the_docstring_add_up() -> None:
    """
    The constants add up to the bounds Build's docstring and the README state: a second round within 870 s, a slot that
    hangs twice named within 1260 s, the launches over within 1470 s, and build within 2250 s, or 1440 s with no hang.
    """
    before = BUILD_LIST_SECONDS + PURGE_SECONDS
    launch = LAUNCH_BUDGET_SECONDS + 2 * LAUNCH_STEP_SECONDS
    again = RETRY_BUDGET_SECONDS + 2 * LAUNCH_STEP_SECONDS
    after_hang = 5 * DIAGNOSE_SECONDS + PURGE_SECONDS + DIAGNOSE_SECONDS
    finish = CONTENTS_SECONDS + BUILD_STOP_SECONDS + BUILD_SNAPSHOT_SECONDS
    assert (before, launch, again, after_hang, finish) == (150, 510, 390, 210, 780)
    assert before + launch + after_hang == 870
    assert 870 + again == 1260 < 25 * 60
    assert 1260 + after_hang == 1470
    assert 1470 + finish == 2250
    assert before + launch + finish == 1440
    docstring = " ".join(Build.__doc__.split())
    for bound in ("870 s", "1260 s", "1470 s", "2250 s", "1440 s"):
        assert bound in docstring
    readme = " ".join((pathlib.Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8").split())
    for bound in ("within 1260 s (21 minutes)", "within 2250 s (under 38 minutes)", "within 1440 s (24 minutes)"):
        assert bound in readme
    assert f"`CONTENTS_SECONDS`, {CONTENTS_SECONDS} s" in readme


def test_summary_names_what_the_slots_get(config_path: Callable[..., str]) -> None:
    """The build's log line about the contents counts each kind, and names the repositories and images."""
    summary = Config(config_path(**CONTENTS)).contents.summary()
    assert summary.startswith("1 apt repository (infrahouse-release), 3 packages, 2 images to pre-pull (postgres:18, ")
