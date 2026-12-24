"""
Tests for the slot image (SlotImage): the ID that names an image by what goes into it, and slot-image, which makes the
image from one slot: built, cleaned, stopped and exported.

None of them needs a VM, Multipass, qemu-img, root or a network. The ID is told from the config and the cloud-init
file alone. For slot-image, an ImageHost stands in for a Linux host: the fake multipass with FakeSlots behind its
launches, a qemu-img that writes a file, Multipass's directory of the slot's files in a directory of the test's own,
and the clock, which moves only as the fake commands take time.
"""

import hashlib
import json
import logging
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
from typing import Callable, Dict, List, Optional, Set

import pytest
from conftest import BASE_SETTINGS, FakeMultipassCLI
from test_build import JOURNALCTL, PS, Answer, FakeSlots
from test_slot_contents import CONTENTS, RELEASE, Release

import runnerd
from runnerd import (
    BUILD_LIST_SECONDS,
    BUILD_STOP_SECONDS,
    CONTENTS_PATH,
    CONTENTS_SCRIPT_PATH,
    CONTENTS_SECONDS,
    CONTENTS_TRANSFER_SECONDS,
    DIAGNOSE_SECONDS,
    LAUNCH_BUDGET_SECONDS,
    LAUNCH_REPORT_SECONDS,
    LAUNCH_STEP_SECONDS,
    PURGE_SECONDS,
    READY_MARKER,
    RETRY_BUDGET_SECONDS,
    SLOT_CLEAN_SCRIPT,
    SLOT_CLEAN_SCRIPT_PATH,
    SLOT_CLEANED,
    SLOT_IMAGE_CLEAN_SECONDS,
    SLOT_IMAGE_CONVERT,
    SLOT_IMAGE_EXPORT_SECONDS,
    SLOT_IMAGE_NAME,
    SLOT_IMAGE_START_SECONDS,
    SLOT_IMAGE_STOP_SECONDS,
    Build,
    Config,
    Multipass,
    SlotImage,
    SlotImageError,
)

REPOSITORY = pathlib.Path(__file__).parent.parent
CLOUD_INIT = b"#cloud-config\npackages:\n  - git\n"


@pytest.fixture(name="image_config")
def fixture_image_config(config_path: Callable[..., str], tmp_path: pathlib.Path) -> Callable[..., str]:
    """
    Writes host configs whose cloud-init file is there: base.yaml, beside the config.

    :return: a function that writes the config, as config_path does, and returns the file's path.
    """
    (tmp_path / "base.yaml").write_bytes(CLOUD_INIT)
    return config_path


@pytest.fixture(name="image_id")
def fixture_image_id(image_config: Callable[..., str]) -> Callable[..., str]:
    """
    :return: a function that returns the ID of the image a config asks for, from the config's settings.
    """
    return lambda **settings: SlotImage(Config(image_config(**settings)), Multipass("multipass")).image_id()


def test_the_id_is_a_sha_256_in_hex(image_id: Callable[..., str]) -> None:
    """The ID is 64 hex digits, and the same each time it is told."""
    assert re.fullmatch(r"[0-9a-f]{64}", image_id())
    assert image_id() == image_id()


@pytest.mark.parametrize(
    "settings",
    [
        {"image": "jammy"},
        {"image": "file:///var/snap/multipass/common/slot-cache/slot.qcow2"},
        {"disk": "15G"},
        {"disk": "61G"},
        {"packages": ["golang"]},
        {"packages": ["golang", "packer"]},
        {"prepull_images": ["postgres:18"]},
        {"apt_repositories": [RELEASE]},
        {"apt_repositories": [Release.changed(url="https://example.com/")]},
        {"apt_repositories": [Release.changed(suite="jammy")]},
        {"apt_repositories": [Release.changed(components=["main", "extra"])]},
        {"apt_repositories": [Release.changed(key_url="https://example.com/key")]},
        {"apt_repositories": [Release.changed(key_fingerprint="0123456789ABCDEF0123456789ABCDEF01234567")]},
        {"apt_repositories": [Release.changed(name="another")]},
        CONTENTS,
    ],
)
def test_what_goes_into_the_image_changes_the_id(image_id: Callable[..., str], settings: dict) -> None:
    """The config's image, its disk and each of its contents decide what the image holds: each changes the ID."""
    assert image_id(**settings) != image_id()


# One field of a repository, changed: each makes another repository of InfraHouse's release repository.
REPOSITORY_FIELDS = [
    ("name", "another"),
    ("url", "https://example.com/"),
    ("suite", "jammy"),
    ("components", ["main", "extra"]),
    ("components", ["universe"]),
    ("key_url", "https://example.com/key"),
    ("key_fingerprint", "0123456789ABCDEF0123456789ABCDEF01234567"),
]


@pytest.mark.parametrize("field, value", REPOSITORY_FIELDS)
def test_each_field_of_a_repository_changes_the_id(image_id: Callable[..., str], field: str, value: object) -> None:
    """
    A repository that differs from another in one field alone is another repository, and another image: its name, its
    URL, its suite, its components, its key's URL and its key's fingerprint each count. Each is held against the same
    repository with that one field as it was, not against a config without a repository.
    """
    changed = image_id(apt_repositories=[Release.changed(**{field: value})])
    assert changed != image_id(apt_repositories=[RELEASE])
    assert image_id(**{**CONTENTS, "apt_repositories": [Release.changed(**{field: value})]}) != image_id(**CONTENTS)


def test_repositories_that_differ_in_one_field_have_ids_of_their_own(image_id: Callable[..., str]) -> None:
    """No two of those repositories share an ID, nor does any share one with the repository they were made from."""
    repositories = [RELEASE] + [Release.changed(**{field: value}) for field, value in REPOSITORY_FIELDS]
    ids = [image_id(apt_repositories=[repository]) for repository in repositories]
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize(
    "change",
    [
        {"packages": CONTENTS["packages"][:-1]},
        {"packages": CONTENTS["packages"] + ["packer"]},
        {"packages": CONTENTS["packages"][:-1] + ["packer"]},
        {"packages": list(reversed(CONTENTS["packages"]))},
        {"prepull_images": CONTENTS["prepull_images"][:1]},
        {"prepull_images": ["postgres:17"] + CONTENTS["prepull_images"][1:]},
        {"prepull_images": list(reversed(CONTENTS["prepull_images"]))},
        {"apt_repositories": []},
        {"apt_repositories": [RELEASE, Release.changed(name="another")]},
        {"apt_repositories": [Release.changed(name="another"), RELEASE]},
        {"image": "jammy"},
        {"disk": "15G"},
    ],
)
def test_one_change_to_a_config_with_contents_changes_the_id(image_id: Callable[..., str], change: dict) -> None:
    """
    A config that has a repository, packages and images, and the same with one thing changed: a package fewer, more or
    other, an image fewer or other, a repository more or none, another order, another image or disk. Each is another
    image.
    """
    assert image_id(**{**CONTENTS, **change}) != image_id(**CONTENTS)


def test_every_setting_that_changes_the_id_gives_an_id_of_its_own(image_id: Callable[..., str]) -> None:
    """No two of these configs share an ID: packages in a list of one or of two, a repository under another name."""
    packages = [["golang"], ["golang", "packer"], ["packer"], ["packer", "golang"]]
    ids = [image_id(packages=listed) for listed in packages]
    ids += [image_id(apt_repositories=[RELEASE]), image_id(apt_repositories=[RELEASE], packages=["golang"])]
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize("cloud_init", [CLOUD_INIT + b"\n", CLOUD_INIT[:-1], CLOUD_INIT.replace(b"git", b"jq"), b""])
def test_the_cloud_init_files_bytes_change_the_id(
    image_id: Callable[..., str], tmp_path: pathlib.Path, cloud_init: bytes
) -> None:
    """Any byte of the cloud-init file counts, a last newline too: the file is what the slot is built from."""
    before = image_id()
    (tmp_path / "base.yaml").write_bytes(cloud_init)
    assert image_id() != before


@pytest.mark.parametrize(
    "name, value",
    [
        ("SLOT_CONTENTS_SCRIPT", runnerd.SLOT_CONTENTS_SCRIPT + "\n"),
        ("SLOT_CLEAN_SCRIPT", runnerd.SLOT_CLEAN_SCRIPT.replace("fstrim /\n", "")),
        ("SLOT_IMAGE_CONVERT", ["convert", "-O", "qcow2", "-c", "-m", "8", "-o", "compression_type=zlib,compat=1.1"]),
        ("SLOT_IMAGE_CONVERT", ["convert", "-O", "qcow2"]),
        ("SLOT_IMAGE_RECIPE", runnerd.SLOT_IMAGE_RECIPE + 1),
    ],
)
def test_how_the_image_is_made_changes_the_id(
    image_id: Callable[..., str], monkeypatch: pytest.MonkeyPatch, name: str, value: object
) -> None:
    """
    The script that installs the contents, the clean-up, how the disk is exported, and the recipe's number: an image
    made another way is another image.
    """
    before = image_id()
    monkeypatch.setattr(runnerd, name, value)
    assert image_id() != before


def test_the_architecture_changes_the_id(image_id: Callable[..., str], monkeypatch: pytest.MonkeyPatch) -> None:
    """An image boots only on the architecture it was made on: x86-64 and ARM hosts have IDs of their own."""
    ids = set()
    for machine in ("x86_64", "aarch64", "arm64"):
        monkeypatch.setattr(runnerd.platform, "machine", lambda machine=machine: machine)
        ids.add(image_id())
    assert len(ids) == 3


@pytest.mark.parametrize(
    "settings",
    [
        {"host": "another"},
        {"runner_prefix": "i-0123456789abcdef0"},
        {"slots": 3},
        {"slots": 1},
        {"cpus": 2},
        {"memory": "4G"},
        {"labels": ["self-hosted", "Linux", "X64"]},
        {"org": "another"},
        {"token_file": "/etc/runnerd/another-token"},
        {"token_file": None, "token_command": ["/usr/local/bin/ih-github", "runner-app-token"]},
        {"multipass": "/snap/bin/multipass"},
        {"reset": "relaunch"},
        {"runner_group_id": 7},
        {"require_ac_power": True},
        # What Config reads the same: a default written out, empty contents, a fingerprint in lowercase.
        {"image": "noble"},
        {"disk": "60G"},
        {"packages": [], "apt_repositories": [], "prepull_images": []},
    ],
)
def test_what_changes_nothing_in_the_image_leaves_the_id(image_id: Callable[..., str], settings: dict) -> None:
    """
    Who the host is, how many slots it has and how big, its labels, its organization and how it gets its token change
    no byte of the image: hosts that differ in those share one image, with contents or without.
    """
    assert image_id(**settings) == image_id()
    if not set(settings) & set(CONTENTS):
        assert image_id(**CONTENTS, **settings) == image_id(**CONTENTS)


def test_a_fingerprint_in_either_case_is_one_id(image_id: Callable[..., str]) -> None:
    """Config reads a key's fingerprint in either case as the same fingerprint: the ID is the same."""
    lowercase = Release.changed(key_fingerprint=RELEASE["key_fingerprint"].lower())
    assert image_id(apt_repositories=[lowercase]) == image_id(apt_repositories=[RELEASE])


def test_the_order_of_the_configs_keys_and_its_white_space_leave_the_id(
    image_config: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    """The same settings, their keys in another order and the file laid out otherwise, are the same image."""
    path = pathlib.Path(image_config(disk="30G", **CONTENTS))
    before = SlotImage(Config(str(path)), Multipass("multipass")).image_id()
    raw: Dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    raw["apt_repositories"] = [dict(reversed(list(RELEASE.items())))]
    shuffled = tmp_path / "shuffled.json"
    shuffled.write_text(json.dumps(dict(reversed(list(raw.items()))), indent=8) + "\n\n", encoding="utf-8")
    assert list(json.loads(shuffled.read_text(encoding="utf-8"))) == list(reversed(list(raw)))
    assert SlotImage(Config(str(shuffled)), Multipass("multipass")).image_id() == before


def test_the_cloud_init_files_path_leaves_the_id(image_id: Callable[..., str], tmp_path: pathlib.Path) -> None:
    """The same cloud-init file kept elsewhere, as hosts may keep it, is the same image."""
    elsewhere = tmp_path / "elsewhere" / "slot-setup.yaml"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(CLOUD_INIT)
    assert image_id(cloud_init=str(elsewhere)) == image_id()


def test_the_id_is_the_sha_256_of_its_inputs_in_one_spelling(
    image_id: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The ID is the SHA-256 of one JSON document: the inputs, their keys sorted, with no white space. Two hosts that run
    the same runnerd spell it the same, and so name the same image.
    """
    monkeypatch.setattr(runnerd.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(runnerd, "SLOT_CONTENTS_SCRIPT", "contents\n")
    monkeypatch.setattr(runnerd, "SLOT_CLEAN_SCRIPT", "clean\n")
    monkeypatch.setattr(runnerd, "SLOT_IMAGE_CONVERT", ["convert", "-c"])
    monkeypatch.setattr(runnerd, "SLOT_IMAGE_RECIPE", 7)
    clean, cloud_init, contents = (hashlib.sha256(data).hexdigest() for data in (b"clean\n", CLOUD_INIT, b"contents\n"))
    document = (
        '{"architecture":"x86_64",'
        f'"clean_script_sha256":"{clean}",'
        f'"cloud_init_sha256":"{cloud_init}",'
        '"contents":{"apt_repositories":[],"packages":["golang"],"prepull_images":["postgres:18"]},'
        f'"contents_script_sha256":"{contents}",'
        '"disk":"15G","export":["convert","-c"],"image":"noble","recipe":7}'
    )
    assert image_id(disk="15G", packages=["golang"], prepull_images=["postgres:18"]) == (
        hashlib.sha256(document.encode()).hexdigest()
    )


def test_the_id_needs_no_multipass_and_no_token(
    cli: FakeMultipassCLI, image_config: Callable[..., str], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
) -> None:
    """
    slot-image-id runs no program: no multipass, no qemu-img, no token command. A token file that isn't there, and a
    token command that would fail, change nothing: the token is never read.
    """
    no_file = Config(image_config(multipass="/nonexistent/multipass", token_file=str(tmp_path / "no-token")))
    no_command = Config(image_config(token_file=None, token_command=["/nonexistent/token-command"]))
    assert runnerd.slot_image_id(no_file) == 0
    assert runnerd.slot_image_id(no_command) == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 2 and printed[0] == printed[1] == SlotImage(no_file, Multipass("multipass")).image_id()
    assert not cli.calls and not cli.program_calls and not cli.scripts


def test_a_cloud_init_file_that_isnt_there_gives_no_id(image_id: Callable[..., str], tmp_path: pathlib.Path) -> None:
    """Without the cloud-init file there is no telling what the image would hold: no ID, and the error says why."""
    (tmp_path / "base.yaml").unlink()
    with pytest.raises(SlotImageError, match="could not read the cloud-init file: .*base.yaml"):
        image_id()


class CommandLine:
    """`runnerd.py slot-image-id`, run as a host runs it: a process of its own, with its own standard output."""

    def __init__(self, directory: pathlib.Path) -> None:
        """
        :param directory: where the config and its cloud-init file go.
        """
        self.directory = directory
        (directory / "base.yaml").write_bytes(CLOUD_INIT)

    def config(self, **settings: object) -> str:
        """
        :param settings: what the config has besides BASE_SETTINGS and a token file that isn't there; None removes a
            key.
        :return: the config's path.
        """
        raw = {**BASE_SETTINGS, "multipass": "/nonexistent/multipass", "token_file": "/nonexistent/token", **settings}
        path = self.directory / "host.json"
        path.write_text(json.dumps({key: value for key, value in raw.items() if value is not None}), encoding="utf-8")
        return str(path)

    @staticmethod
    def run(*arguments: str) -> subprocess.CompletedProcess:
        """
        :param arguments: what follows runnerd.py on the command line.
        :return: the finished command.
        """
        return subprocess.run(
            [sys.executable, str(REPOSITORY / "runnerd.py"), *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )


@pytest.fixture(name="command_line")
def fixture_command_line(tmp_path: pathlib.Path) -> CommandLine:
    """
    :return: the command line, with a cloud-init file in tmp_path.
    """
    return CommandLine(tmp_path)


@pytest.mark.parametrize("options", [[], ["--debug"]])
def test_slot_image_id_prints_the_id_and_nothing_else(command_line: CommandLine, options: list) -> None:
    """
    Standard output is one line, the ID, with --debug too: what the log says goes to standard error. The command needs
    no Multipass and no token: neither is there.
    """
    config = command_line.config(disk="15G", **CONTENTS)
    result = command_line.run("slot-image-id", "--config", config, *options)
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(r"[0-9a-f]{64}\n", result.stdout)
    assert ("DEBUG the slot image's ID is the SHA-256 of {" in result.stderr) is bool(options)
    # The same ID as the same config gives in this process, on this machine.
    assert result.stdout.strip() == SlotImage(Config(config), Multipass("multipass")).image_id()


def test_slot_image_id_with_a_log_file_prints_the_id_alone(command_line: CommandLine, tmp_path: pathlib.Path) -> None:
    """With --log, the log goes to the file, and standard output is still the ID's alone."""
    log = tmp_path / "runnerd.log"
    result = command_line.run("slot-image-id", "--debug", "--log", str(log), "--config", command_line.config())
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(r"[0-9a-f]{64}\n", result.stdout)
    assert result.stderr == ""
    assert "the slot image's ID is the SHA-256 of" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("options", [[], ["--debug"]])
def test_slot_image_id_that_fails_prints_nothing_on_standard_output(
    command_line: CommandLine, tmp_path: pathlib.Path, options: list
) -> None:
    """
    No cloud-init file, or a config runnerd doesn't take: the exit code is 1, standard output is empty, so nothing can
    be taken for an ID, and standard error says what is wrong.
    """
    missing = command_line.run("slot-image-id", "--config", command_line.config(cloud_init="absent.yaml"), *options)
    assert (missing.returncode, missing.stdout) == (1, "")
    assert "no ID for the slot image: could not read the cloud-init file" in missing.stderr
    refused = command_line.run("slot-image-id", "--config", command_line.config(packages="golang"), *options)
    assert (refused.returncode, refused.stdout) == (1, "")
    assert "packages is a list of Debian package names" in refused.stderr
    assert not (tmp_path / "runnerd.log").exists()


# The other instances of the host, which slot-image leaves alone: a pool's slots, and one more.
OTHERS = {"mac-1": "Running", "mac-2": "Stopped", "mac-3": "Running", "another": "Running"}
M = "multipass"
N = SLOT_IMAGE_NAME


class ImageHost(FakeSlots):  # pylint: disable=too-many-instance-attributes
    """
    A Linux host that makes the slot image, as root, behind a FakeMultipassCLI. Besides FakeSlots' launches, it has a
    start that boots the slot, the clean-up's script, a qemu-img, and Multipass's directory of each instance's files,
    where a launch leaves the slot's disk. ran has every program runnerd ran, multipass and qemu-img, in order, and
    timeouts the time each was given.

    - clean_up: what the clean-up's script answers: its exit code, standard output and standard error.
    - disks: the disks a launch leaves in the slot's directory, beside cloud-init-config.iso.
    - exported: what qemu-img writes to its file; None: it writes none.
    - stubborn: the slot doesn't stop gracefully once it has booted again.
    - breaks, hangs: the steps (see step()) that fail, or that never return.
    """

    def __init__(
        self,
        cli: FakeMultipassCLI,
        directory: pathlib.Path,
        config: Callable[..., str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        :param cli: the stand-in for multipass.
        :param directory: where the host's files go.
        :param config: writes a config whose cloud-init file is there, and returns its path.
        :param monkeypatch: to make runnerd's platform, user, qemu-img and Multipass's directory this host's.
        """
        super().__init__(cli)
        self.config = config
        self.instances = directory / "instances"
        self.qemu_img = directory / "bin" / "qemu-img"
        self.output = directory / "images" / "slot.qcow2"
        for made in (self.instances, self.qemu_img.parent, self.output.parent):
            made.mkdir()
        self.qemu_img.write_text("#!/bin/sh\nexit 64\n", encoding="utf-8")
        self.qemu_img.chmod(0o755)
        self.ran: List[List[str]] = []
        self.timeouts: List[Optional[float]] = []
        self.breaks: Set[str] = set()
        self.hangs: Set[str] = set()
        self.clean_up: Answer = (0, f"{SLOT_CLEANED}\n", "")
        self.disks = ["ubuntu-24.04-server-cloudimg-amd64.img"]
        self.exported: Optional[bytes] = b"QFI\xfb a compressed qcow2\n"
        self.stubborn = False
        self.unbroken = cli.answer
        cli.answer = self.answer  # type: ignore[method-assign]
        cli.handlers["start"] = self.start
        cli.handlers["delete"] = self.delete
        cli.programs[str(self.qemu_img)] = self.convert
        cli.instances.update(OTHERS)
        monkeypatch.setattr(runnerd, "MULTIPASS_INSTANCES", str(self.instances))
        monkeypatch.setattr(runnerd, "QEMU_IMG", str(self.qemu_img))
        monkeypatch.setattr(runnerd.sys, "platform", "linux")
        monkeypatch.setattr(runnerd.os, "geteuid", lambda: 0, raising=False)

    @property
    def partial(self) -> pathlib.Path:
        """
        :return: the file the export is written to, beside the output.
        """
        return self.output.with_name(self.output.name + runnerd.SLOT_IMAGE_PARTIAL)

    def answer(self, args: List[str]) -> Answer:
        """
        multipass's answer to a command: a failure, for a step that breaks.

        :param args: the command and its arguments.
        :return: the exit code, standard output and standard error.
        """
        if self.step([M, *args]) in self.breaks:
            return 1, "", f"{args[0]} failed: the test broke it\n"
        return self.unbroken(args)

    def convert(self, args: List[str]) -> Answer:
        """
        qemu-img convert <options> <disk> <file>: writes the file, if the disk is there.

        :param args: qemu-img's arguments.
        :return: the exit code, standard output and standard error.
        """
        disk, target = args[-2:]
        if "export" in self.breaks or not os.path.isfile(disk):
            return 1, "", f"qemu-img: warning: a line before\nqemu-img: Could not open '{disk}': the test broke it\n"
        if self.exported is not None:
            pathlib.Path(target).write_bytes(self.exported)
        return 0, "", ""

    def delete(self, args: List[str]) -> Answer:
        """
        multipass delete --purge: the instance goes, with its files.

        :param args: delete's arguments.
        :return: success.
        """
        self.cli.instances.pop(args[-1], None)
        shutil.rmtree(self.instances / args[-1], ignore_errors=True)
        return 0, "", ""

    def exec(self, args: List[str]) -> Answer:
        """
        multipass exec: the clean-up's script answers clean_up; anything else as FakeSlots answers it.

        :param args: exec's arguments.
        :return: the exit code, standard output and standard error.
        """
        if args[args.index("--") + 1 :] == ["sudo", "bash", SLOT_CLEAN_SCRIPT_PATH]:
            return self.clean_up
        return super().exec(args)

    def launch(self, args: List[str]) -> Answer:
        """
        multipass launch that returns: one that succeeds leaves the slot's files in Multipass's directory.

        :param args: launch's arguments.
        :return: the exit code, standard output and standard error.
        """
        answer = super().launch(args)
        if answer[0] == 0:
            directory = self.instances / args[args.index("--name") + 1]
            directory.mkdir(exist_ok=True)
            for name in self.disks + ["cloud-init-config.iso"]:
                (directory / name).write_bytes(b"a slot's disk\n")
        return answer

    def make(self, **settings: object) -> int:
        """
        `runnerd.py slot-image --config <config> --output <output>`.

        :param settings: the config's settings besides the tests' own (see config_path).
        :return: the exit code.
        """
        return runnerd.slot_image(self.config(**settings), str(self.output))

    def names(self) -> List[str]:
        """
        :return: the step of each program that ran, in order (see step()).
        """
        return [self.step(argv, number) for number, argv in enumerate(self.ran)]

    def start(self, args: List[str]) -> Answer:
        """
        multipass start: the slot boots, and from then on doesn't stop gracefully if it is stubborn.

        :param args: start's arguments.
        :return: success.
        """
        self.cli.instances[args[-1]] = "Running"
        self.cli.refuse_graceful_stop = self.stubborn
        return 0, "", ""

    def step(self, argv: List[str], number: Optional[int] = None) -> str:
        """
        Names the step of slot-image a command belongs to: list, leftover's delete, launch, cloud-init, ready check,
        contents' document, contents' script, contents, build's stop, start, clean-up's script, clean-up, stop, forced
        stop, export, delete.

        :param argv: the command.
        :param number: its place in ran; the command that is running, if left out.
        :return: the step's name.
        """
        if argv[0] == str(self.qemu_img):
            return "export"
        earlier = [ran[1] for ran in (self.ran[:-1] if number is None else self.ran[:number]) if ran[0] == M]
        args = argv[1:]
        command = tuple(args[args.index("--") + 1 :]) if "--" in args else ()
        in_the_slot = {
            ("cloud-init", "status", "--wait"): "cloud-init",
            ("test", "-f", READY_MARKER): "ready check",
            ("sudo", "bash", SLOT_CLEAN_SCRIPT_PATH): "clean-up",
        }
        sent = {
            CONTENTS_PATH: "contents' document",
            CONTENTS_SCRIPT_PATH: "contents' script",
            SLOT_CLEAN_SCRIPT_PATH: "clean-up's script",
        }
        steps = {
            "exec": in_the_slot.get(command, "contents" if CONTENTS_PATH in command else "exec"),
            "transfer": sent.get(args[-1].split(":", 1)[-1], "transfer"),
            "stop": "forced stop" if "--force" in args else ("stop" if "start" in earlier else "build's stop"),
            "delete": "delete" if "launch" in earlier else "leftover's delete",
        }
        return steps.get(args[0], args[0])

    def takes(self, argv: List[str], _timeout: Optional[float]) -> float:
        """
        How long a command takes, as FakeSlots says; a step that hangs takes forever. Records the command.

        :param argv: the command.
        :return: its seconds.
        """
        self.ran.append(list(argv))
        self.timeouts.append(_timeout)
        took = super().takes(argv, _timeout)
        return math.inf if self.step(argv) in self.hangs else took


@pytest.fixture(name="host")
def fixture_host(
    cli: FakeMultipassCLI, image_config: Callable[..., str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> ImageHost:
    """
    :return: a Linux host that makes the slot image, as root, with runnerd's clock the fake multipass's.
    """
    monkeypatch.setattr(runnerd.time, "monotonic", lambda: cli.clock)
    return ImageHost(cli, tmp_path, image_config, monkeypatch)


@pytest.fixture(name="log")
def fixture_log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """
    :return: runnerd's log, from INFO up.
    """
    caplog.set_level(logging.INFO, logger="runnerd")
    return caplog


def test_the_whole_run_command_by_command(host: ImageHost, cli: FakeMultipassCLI, tmp_path: pathlib.Path) -> None:
    """
    slot-image, with a slot an earlier run left: it lists the instances and deletes the leftover; launches the slot
    from the config's image, sizes and cloud-init file, and waits for its setup; sends and runs the pool's contents;
    stops the slot; boots it once more, sends the clean-up through a pipe and runs it as root; stops the slot; exports
    its disk with qemu-img, by its full path, to a file beside the output; and deletes the slot. Each wait has its
    bound. Then the output has its name, and nothing else is left.
    """
    cli.instances[N] = "Stopped"
    (host.instances / N).mkdir()
    (host.instances / N / "left-by-an-earlier-run.img").write_bytes(b"old\n")
    assert host.make(cpus=2, memory="4G", disk="15G", image="noble", **CONTENTS) == 0
    disk = str(host.instances / N / "ubuntu-24.04-server-cloudimg-amd64.img")
    launch = [M, "launch", "noble", "--name", N, "--cpus", "2", "--memory", "4G", "--disk", "15G"]
    launch += ["--cloud-init", str(tmp_path / "base.yaml"), "--timeout", str(LAUNCH_BUDGET_SECONDS - 30)]
    assert list(zip(host.ran, host.timeouts)) == [
        ([M, "list", "--format", "json"], BUILD_LIST_SECONDS),
        ([M, "delete", "--purge", N], PURGE_SECONDS),
        (launch, LAUNCH_BUDGET_SECONDS),
        ([M, "exec", N, "--", "cloud-init", "status", "--wait"], LAUNCH_BUDGET_SECONDS),
        ([M, "exec", N, "--", "test", "-f", READY_MARKER], LAUNCH_BUDGET_SECONDS),
        ([M, "transfer", "-", f"{N}:{CONTENTS_PATH}"], CONTENTS_TRANSFER_SECONDS),
        ([M, "transfer", "-", f"{N}:{CONTENTS_SCRIPT_PATH}"], CONTENTS_TRANSFER_SECONDS),
        ([M, "exec", N, "--", "sudo", "python3", "-I", CONTENTS_SCRIPT_PATH, CONTENTS_PATH], CONTENTS_SECONDS),
        ([M, "stop", N], BUILD_STOP_SECONDS),
        ([M, "start", N], SLOT_IMAGE_START_SECONDS),
        ([M, "transfer", "-", f"{N}:{SLOT_CLEAN_SCRIPT_PATH}"], CONTENTS_TRANSFER_SECONDS),
        ([M, "exec", N, "--", "sudo", "bash", SLOT_CLEAN_SCRIPT_PATH], SLOT_IMAGE_CLEAN_SECONDS),
        ([M, "stop", N], SLOT_IMAGE_STOP_SECONDS),
        ([str(host.qemu_img), *SLOT_IMAGE_CONVERT, disk, str(host.partial)], SLOT_IMAGE_EXPORT_SECONDS),
        ([M, "delete", "--purge", N], PURGE_SECONDS),
    ]
    assert host.names() == [
        "list",
        "leftover's delete",
        "launch",
        "cloud-init",
        "ready check",
        "contents' document",
        "contents' script",
        "contents",
        "build's stop",
        "start",
        "clean-up's script",
        "clean-up",
        "stop",
        "export",
        "delete",
    ]
    assert host.output.read_bytes() == host.exported
    assert sorted(path.name for path in host.output.parent.iterdir()) == ["slot.qcow2"]
    assert cli.instances == OTHERS
    assert not (host.instances / N).exists()


def test_the_export_is_the_one_that_worked_on_ec2(host: ImageHost) -> None:
    """qemu-img is called by its full path, with the arguments that made the image Multipass's own qemu read."""
    assert runnerd.QEMU_IMG == str(host.qemu_img)
    assert host.make() == 0
    export = host.ran[host.names().index("export")]
    assert export[:-2] == [str(host.qemu_img)] + "convert -O qcow2 -c -m 8 -o compression_type=zstd,compat=1.1".split()


def test_qemu_img_and_multipass_s_directory_are_ubuntu_s() -> None:
    """qemu-img is qemu-utils', by its full path, and a slot's disk is looked for where the Multipass snap keeps it."""
    assert runnerd.QEMU_IMG == "/usr/bin/qemu-img"
    assert runnerd.MULTIPASS_INSTANCES == "/var/snap/multipass/common/data/multipassd/vault/instances"


def test_the_clean_up_reaches_the_slot_through_a_pipe(host: ImageHost, cli: FakeMultipassCLI) -> None:
    """
    The clean-up's script goes into the slot as the other scripts do: on multipass transfer's standard input, as
    bytes, which is a pipe. No file of the host's is opened for multipass, which a snap may get empty.
    """
    assert host.make(**CONTENTS) == 0
    sent = cli.options[cli.calls.index(["transfer", "-", f"{N}:{SLOT_CLEAN_SCRIPT_PATH}"])]
    assert sent["input"] == SLOT_CLEAN_SCRIPT.encode()
    assert all("stdin" not in options and "stdout" not in options for options in cli.options)
    assert all(options["capture_output"] is True for options in cli.options)


@pytest.mark.parametrize("slots", [1, 3, 12])
def test_one_slot_is_built_whatever_slots_says(host: ImageHost, cli: FakeMultipassCLI, slots: int) -> None:
    """
    The image comes from one slot, under its own name, whatever the config's slots. No other instance is touched: no
    command names a pool's slot, and the instances that were there are as they were.
    """
    assert host.make(slots=slots, **CONTENTS) == 0
    assert host.launches() == [N]
    instances = [argument for argv in host.ran for argument in argv if argument.split(":")[0] in list(OTHERS) + [N]]
    assert {argument.split(":")[0] for argument in instances} == {N}
    assert not [argv for argv in host.ran if any(re.fullmatch(r"mac-\d+(:.*)?", argument) for argument in argv)]
    assert cli.instances == OTHERS


@pytest.mark.parametrize("pool", ["mac", "ec2", "runnerd", "runnerd-slot", "runnerd-slot-image", "image"])
def test_no_pool_has_a_slot_of_the_image_s_name(image_config: Callable[..., str], pool: str) -> None:
    """A pool's slots are <host>-<n>, and end in a number: the image's slot is none of them, whatever the host."""
    assert not re.search(r"-\d+$", SLOT_IMAGE_NAME)
    assert SLOT_IMAGE_NAME not in Config(image_config(host=pool, slots=99)).slot_names()
    # A name Multipass takes: letters, digits and -, a letter first.
    assert re.fullmatch(r"[a-z][a-z0-9-]*[a-z0-9]", SLOT_IMAGE_NAME)


@pytest.mark.parametrize("reset", ["snapshot", "relaunch"])
def test_no_snapshot_is_taken(host: ImageHost, cli: FakeMultipassCLI, reset: str) -> None:
    """The slot's disk is exported, not snapshotted: whatever the config's reset, no snapshot and no restore."""
    assert host.make(reset=reset) == 0
    assert cli.commands("snapshot") == [] and cli.commands("restore") == []


def test_build_still_snapshots_the_pool_s_slots(host: ImageHost, cli: FakeMultipassCLI, log) -> None:
    """build is as it was: the config's slots, each with its clean snapshot, and no word of an earlier run."""
    del cli.instances["mac-3"]
    cli.instances.update({"mac-1": "Stopped", "mac-2": "Stopped"})
    assert Build(Config(host.config()), Multipass(M), True, True).run() == 0
    assert sorted(host.launches()) == ["mac-1", "mac-2"]
    assert sorted(cli.commands("snapshot")) == [["snapshot", name, "--name", "clean"] for name in ("mac-1", "mac-2")]
    assert "an earlier run left it" not in log.text


@pytest.mark.parametrize(
    "token",
    [
        {"token_file": "/nonexistent/github-token"},
        {"token_file": None, "token_command": ["/nonexistent/token-command"]},
        {"token_file": None, "token_command": ["/bin/false"]},
    ],
)
def test_the_token_is_never_read(host: ImageHost, monkeypatch: pytest.MonkeyPatch, token: dict) -> None:
    """
    A config needs a token's settings to load, and slot-image uses none of them: a token file that isn't there, and a
    token command that would fail, make the image all the same.
    """

    def read(_self: object) -> str:
        raise AssertionError("slot-image read the token")

    monkeypatch.setattr(Config, "token", read)
    monkeypatch.setattr(runnerd.TokenCommand, "token", read)
    assert host.make(**token, **CONTENTS) == 0
    assert host.output.exists()


def test_the_log_says_how_long_each_step_took_and_the_image_s_size(host: ImageHost, log) -> None:
    """The log has each step's seconds, the disk's size and the image's, and the ID of the image that was made."""
    took = {"launch": 150, "contents": 37, "build's stop": 3, "start": 9, "clean-up": 6, "stop": 2, "export": 29}
    host.seconds = lambda argv: float(took.get(host.step(argv), 0))
    host.exported = b"x" * 1_682_000
    assert host.make(**CONTENTS) == 0
    image_id = SlotImage(Config(host.config(**CONTENTS)), Multipass(M)).image_id()
    assert f"making the slot image {image_id}, from" in log.text
    assert f"[{N}] building the image's slot, from noble: 4 CPUs, 16G of memory, a disk of 60G" in log.text
    assert f"[{N}] the pool's contents are in, after 37 s" in log.text
    assert f"[{N}] built and stopped, in 190 s" in log.text
    assert f"[{N}] booted once more and cleaned, in 15 s" in log.text
    assert f"[{N}] stopped, in 2 s" in log.text
    assert f"[{N}] exported in 29 s: a disk of 14 bytes to a file of 1682000 bytes" in log.text
    assert f"[{N}] deleted, in 0 s" in log.text
    assert f"the slot image is {host.output}: 1682000 bytes (0.00 GB), made in 236 s" in log.text


def test_the_image_s_size_in_gigabytes(host: ImageHost, log, monkeypatch: pytest.MonkeyPatch) -> None:
    """The image's size is logged in bytes and in GB, as EC2's 1.68 GB."""
    monkeypatch.setattr(runnerd.os.path, "getsize", lambda _path: 1_682_000_000)
    assert host.make() == 0
    assert "1682000000 bytes (1.68 GB)" in log.text


def test_an_earlier_image_is_replaced_once_the_new_one_is_whole(host: ImageHost) -> None:
    """
    A run that succeeds over an earlier image, and over what an interrupted run left beside it, leaves the new image
    under the output's name, and nothing beside it. Until the export is whole, the name still holds the earlier one.
    """
    host.output.write_bytes(b"an earlier image\n")
    host.partial.write_bytes(b"half of an image, from a run that was killed\n")
    seen = []
    convert = host.convert

    def convert_and_look(args: List[str]) -> Answer:
        answer = convert(args)
        seen.append((host.output.read_bytes(), host.partial.read_bytes()))
        return answer

    host.cli.programs[str(host.qemu_img)] = convert_and_look
    assert host.make() == 0
    assert seen == [(b"an earlier image\n", host.exported)]
    assert host.output.read_bytes() == host.exported
    assert not host.partial.exists()


def test_the_image_gets_its_name_only_after_the_slot_is_deleted(host: ImageHost) -> None:
    """While the slot is deleted, last, the output's name holds no image yet: it is there once nothing is left."""
    seen = []
    delete = host.delete

    def delete_and_look(args: List[str]) -> Answer:
        seen.append((host.output.exists(), host.partial.exists()))
        return delete(args)

    host.cli.handlers["delete"] = delete_and_look
    assert host.make() == 0
    assert seen == [(False, True)]
    assert host.output.exists() and not host.partial.exists()


# Each step that ends slot-image when it fails, and whether the slot is there afterwards. A leftover's delete needs a
# leftover, which then stays; a launch that multipass refuses leaves no instance.
STEPS = {
    "list": False,
    "leftover's delete": True,
    "launch": False,
    "cloud-init": True,
    "ready check": True,
    "contents' document": True,
    "contents' script": True,
    "contents": True,
    "build's stop": True,
    "start": True,
    "clean-up's script": True,
    "clean-up": True,
    "forced stop": True,
    "export": True,
    "delete": True,
}


class Failed:  # pylint: disable=too-few-public-methods
    """What a run of slot-image that failed must have left."""

    @staticmethod
    def check(host: ImageHost, log: pytest.LogCaptureFixture, earlier: Optional[bytes], there: bool) -> None:
        """
        No file has the output's name, unless an earlier run left one, which is untouched; nothing is beside it; the
        slot is left, if it is there; the other instances are as they were; and the log says so.

        :param host: the host slot-image ran on.
        :param log: runnerd's log.
        :param earlier: the earlier image, if there was one.
        :param there: whether the slot is there afterwards.
        """
        if earlier is None:
            assert not host.output.exists()
        else:
            assert host.output.read_bytes() == earlier
        assert not host.partial.exists()
        assert (N in host.cli.instances) is there
        assert {name: state for name, state in host.cli.instances.items() if name != N} == OTHERS
        assert "no slot image: " in log.text
        assert "the slot image is" not in log.text


@pytest.mark.parametrize("earlier", [None, b"an earlier image\n"])
@pytest.mark.parametrize("step", list(STEPS))
def test_a_step_that_fails_ends_it_with_no_image_and_the_slot_left(
    host: ImageHost, log, step: str, earlier: Optional[bytes]
) -> None:
    """
    Each step failing: the exit code is 1, no file has the output's name (an earlier image is untouched), nothing is
    left beside it, and the slot is left as it is, to be looked into: nothing deletes it, and the log says how to look.
    """
    if earlier is not None:
        host.output.write_bytes(earlier)
    if step == "leftover's delete":
        host.cli.instances[N] = "Stopped"
    host.breaks = {step, "stop"} if step == "forced stop" else {step}
    assert host.make(**CONTENTS) == 1
    Failed.check(host, log, earlier, STEPS[step])
    names = host.names()
    assert names[-1] == step
    assert ("export" in names) is (step in ("export", "delete"))
    assert names.count("delete") == (1 if step == "delete" else 0)
    assert f"[{N}] left as it is, to be looked into: multipass list says whether it is there" in log.text
    assert "The next slot-image deletes it first" in log.text


@pytest.mark.parametrize("earlier", [None, b"an earlier image\n"])
@pytest.mark.parametrize("step", [step for step in STEPS if step not in ("launch", "cloud-init", "ready check")])
def test_a_step_that_runs_out_of_its_time_ends_it_the_same_way(
    host: ImageHost, log, step: str, earlier: Optional[bytes]
) -> None:
    """
    Each step timing out, the launch apart, which is tried again: the command is killed at its bound, the exit code is
    1, no file has the output's name (an earlier image is untouched), and the slot is left as it is.
    """
    if earlier is not None:
        host.output.write_bytes(earlier)
    if step == "leftover's delete":
        host.cli.instances[N] = "Stopped"
    host.hangs = {step, "stop"} if step == "forced stop" else {step}
    assert host.make(**CONTENTS) == 1
    # A launch that multipass never answered may have left an instance; any other step's slot is as STEPS says.
    Failed.check(host, log, earlier, STEPS[step])
    assert host.names()[-1] == step
    assert host.timeouts[-1] is not None and host.cli.clock >= host.timeouts[-1]
    assert f"[{N}] left as it is, to be looked into" in log.text


def test_an_export_that_fails_says_what_qemu_img_said(host: ImageHost, log) -> None:
    """qemu-img's exit code and the last line of its standard error are the cause in the log."""
    host.breaks = {"export"}
    assert host.make() == 1
    disk = host.instances / N / host.disks[0]
    assert (
        f"no slot image: the export of {disk} failed: qemu-img exited 1: qemu-img: Could not open '{disk}': the test "
        "broke it"
    ) in log.text
    assert host.cli.instances[N] == "Stopped"


@pytest.mark.parametrize("exported, said", [(None, "the export can't be read"), (b"", "left an empty file")])
def test_an_export_that_left_no_image_is_a_failure(host: ImageHost, log, exported: Optional[bytes], said: str) -> None:
    """qemu-img exiting 0 isn't enough: without a file, or with an empty one, there is no image, and the slot stays."""
    host.exported = exported
    assert host.make() == 1
    Failed.check(host, log, None, True)
    assert "qemu-img exited 0" in log.text and said in log.text
    assert "delete" not in host.names()


def test_an_export_that_runs_out_of_its_time_is_killed_at_its_bound(host: ImageHost, log) -> None:
    """The export has SLOT_IMAGE_EXPORT_SECONDS: past them qemu-img is killed, and what it wrote is removed."""
    convert = host.convert

    def convert_half(args: List[str]) -> Answer:
        raise AssertionError(f"a command that hangs returns nothing: {convert(args)}")

    host.cli.programs[str(host.qemu_img)] = convert_half
    host.partial.write_bytes(b"what qemu-img had written when it was killed\n")
    host.hangs = {"export"}
    assert host.make() == 1
    assert f"took over {SLOT_IMAGE_EXPORT_SECONDS} s" in log.text
    assert host.cli.clock == SLOT_IMAGE_EXPORT_SECONDS
    Failed.check(host, log, None, True)


@pytest.mark.parametrize("hang", ["hang", "multipass timeout", "cloud-init hangs"])
def test_a_launch_that_hangs_once_is_looked_into_and_tried_once_more(host: ImageHost, log, hang: str) -> None:
    """
    As build does on Linux: a launch that hangs is looked into and deleted, and the slot is launched once more, with
    the second launch's budget. The image is made.
    """
    host.plan(N, hang)
    assert host.make(**CONTENTS) == 0
    assert host.launches() == [N, N]
    launches = [number for number, name in enumerate(host.names()) if name == "launch"]
    assert [host.timeouts[number] for number in launches] == [LAUNCH_BUDGET_SECONDS, RETRY_BUDGET_SECONDS]
    between = host.ran[launches[0] + 1 : launches[1]]
    assert [M, "delete", "--purge", N] in between
    assert [argv[0] for argv in between if argv[0] in (PS, JOURNALCTL)] == [PS, JOURNALCTL]
    assert f"[{N}] the launch hung" in log.text
    assert host.output.read_bytes() == host.exported
    assert host.cli.instances == OTHERS


@pytest.mark.parametrize("earlier", [None, b"an earlier image\n"])
@pytest.mark.parametrize("hang", ["hang", "multipass timeout", "cloud-init hangs"])
def test_a_launch_that_hangs_twice_ends_it(host: ImageHost, log, hang: str, earlier: Optional[bytes]) -> None:
    """
    A launch that hangs again isn't tried a third time: the exit code is 1 and there is no image. build has looked
    into the slot and deleted it by then, so nothing is left, and the log doesn't say that anything is.
    """
    if earlier is not None:
        host.output.write_bytes(earlier)
    host.plan(N, hang, hang)
    assert host.make(**CONTENTS) == 1
    assert host.launches() == [N, N]
    assert f"[{N}] the launch hung again" in log.text
    assert "left as it is" not in log.text
    Failed.check(host, log, earlier, False)
    assert "start" not in host.names() and "export" not in host.names()


@pytest.mark.parametrize(
    "answer, said",
    [
        # The script never ran: an empty file in its place exits 0 and prints nothing.
        ((0, "", ""), "it printed nothing"),
        ((0, "\n  \n", "bash: warning: setlocale: LC_ALL: cannot change locale\n"), "it printed nothing"),
        # It stopped half-way, with an exit code or without one.
        ((1, "", "rm: cannot remove '/var/log/journal/0a1b': Read-only file system\n"), "Read-only file system"),
        ((1, "", ""), "(exit 1): it said nothing on its standard error"),
        ((124, "", "cloud-init: timed out\n"), "(exit 124): cloud-init: timed out"),
        ((0, "Cloud-init v. 25.2 running 'clean'\n", ""), "it printed \"Cloud-init v. 25.2 running 'clean'\" last"),
        # Its last line, but not last, or with an exit code: neither says that it ran to its end.
        ((0, f"{SLOT_CLEANED}\nfstrim: /: the discard operation is not supported\n", ""), "the discard operation"),
        ((1, f"{SLOT_CLEANED}\n", "exit 1 all the same\n"), "(exit 1): exit 1 all the same"),
        ((0, f"{SLOT_CLEANED} and more\n", ""), "and more' last"),
    ],
)
def test_a_clean_up_that_didnt_run_to_its_end_exports_nothing(host: ImageHost, log, answer: Answer, said: str) -> None:
    """
    An uncleaned image is never exported. The clean-up ran to its end only if it exited 0 and the last line it printed
    is SLOT_CLEANED: a script that never ran and exits 0, and one that stops half-way, end slot-image with no image.
    The slot is left running, as it is, and nothing stops or exports it.
    """
    host.clean_up = answer
    assert host.make(**CONTENTS) == 1
    assert host.names()[-1] == "clean-up"
    assert said in log.text
    assert "no slot image: the clean-up" in log.text
    Failed.check(host, log, None, True)
    assert host.cli.instances[N] == "Running"


@pytest.mark.parametrize(
    "printed",
    [
        f"{SLOT_CLEANED}\n",
        f"{SLOT_CLEANED}",
        f"  {SLOT_CLEANED}  \n\n",
        f"Cloud-init v. 25.2 running 'clean'\nfstrim: 3 GiB trimmed\n{SLOT_CLEANED}\n",
    ],
)
def test_a_clean_up_that_ran_to_its_end_is_exported(host: ImageHost, printed: str) -> None:
    """Exit code 0 and SLOT_CLEANED as the last line printed, whatever came before it, or on standard error."""
    host.clean_up = (0, printed, "a warning on standard error\n")
    assert host.make(**CONTENTS) == 0
    assert host.output.read_bytes() == host.exported


@pytest.mark.parametrize("how", ["refuses", "hangs"])
def test_a_slot_that_doesnt_stop_is_forced_off_then_exported(host: ImageHost, log, how: str) -> None:
    """
    The cleaned slot gets SLOT_IMAGE_STOP_SECONDS to stop gracefully. If it doesn't, by refusing or by not answering,
    it is forced off, which is safe after the clean-up's sync, and the log says so. Nothing boots it again: the next
    command is the export.
    """
    if how == "refuses":
        host.stubborn = True
    else:
        host.hangs = {"stop"}
    assert host.make(**CONTENTS) == 0
    names = host.names()
    stop = names.index("stop")
    assert names[stop:] == ["stop", "forced stop", "export", "delete"]
    assert host.ran[stop + 1] == [M, "stop", "--force", N]
    assert host.timeouts[stop : stop + 2] == [SLOT_IMAGE_STOP_SECONDS] * 2
    assert f"[{N}] didn't stop gracefully" in log.text
    assert "forcing it off, which is safe now that the clean-up has synced its disk" in log.text
    assert host.output.read_bytes() == host.exported


def test_nothing_boots_the_slot_between_its_stop_and_the_export(host: ImageHost) -> None:
    """After the clean-up, only stop, qemu-img and delete run: no exec, transfer or start, which would boot the slot."""
    assert host.make(**CONTENTS) == 0
    names = host.names()
    assert names[names.index("clean-up") + 1 :] == ["stop", "export", "delete"]


@pytest.mark.parametrize("disk", ["ubuntu-24.04-server-cloudimg-amd64.img", "slot.qcow2"])
def test_the_slot_s_one_disk_is_exported(host: ImageHost, disk: str) -> None:
    """
    A slot launched from Ubuntu's image has a *.img, and one launched from an image file has that file's name: either
    is the disk, beside cloud-init-config.iso, which isn't.
    """
    host.disks = [disk]
    assert host.make() == 0
    export = host.ran[host.names().index("export")]
    assert export[-2:] == [str(host.instances / N / disk), str(host.partial)]


@pytest.mark.parametrize(
    "disks, said",
    [
        (
            [],
            "has no disks in {directory}, where a slot has one file that ends in .img or .qcow2: found "
            "cloud-init-config.iso",
        ),
        (
            ["slot.qcow2", "ubuntu-24.04-server-cloudimg-amd64.img"],
            "has 2 disks in {directory}, where a slot has one file that ends in .img or .qcow2: found "
            "cloud-init-config.iso, slot.qcow2, ubuntu-24.04-server-cloudimg-amd64.img",
        ),
    ],
)
def test_no_disk_or_more_than_one_names_what_was_found(host: ImageHost, log, disks: List[str], said: str) -> None:
    """No disk, or more than one candidate: nothing is exported, and the error names the files that are there."""
    host.disks = disks
    assert host.make() == 1
    assert f"no slot image: {N} " + said.format(directory=host.instances / N) in log.text
    assert "export" not in host.names()
    Failed.check(host, log, None, True)


def test_a_directory_named_as_a_disk_is_no_disk(host: ImageHost) -> None:
    """Only a file is a disk: a directory that ends as one isn't a second candidate."""
    launch = host.launch

    def launch_with_a_directory(args: List[str]) -> Answer:
        answer = launch(args)
        (host.instances / N / "snapshots.img").mkdir()
        return answer

    host.cli.handlers["launch"] = launch_with_a_directory
    assert host.make() == 0


def test_a_slot_s_directory_that_isnt_there_is_a_failure(host: ImageHost, log, monkeypatch) -> None:
    """Multipass's directory elsewhere, or unreadable: the error says where the disk was looked for."""
    monkeypatch.setattr(runnerd, "MULTIPASS_INSTANCES", str(host.instances / "elsewhere"))
    assert host.make() == 1
    assert f"no slot image: could not look for {N}'s disk: " in log.text
    Failed.check(host, log, None, True)


@pytest.mark.parametrize("how", ["missing", "not executable"])
def test_without_qemu_img_nothing_is_launched(host: ImageHost, log, how: str) -> None:
    """
    A host without qemu-img is told so, with the package that has it, before the slot's build: nothing is listed,
    deleted or launched.
    """
    if how == "missing":
        host.qemu_img.unlink()
    elif sys.platform == "win32":
        pytest.skip("Windows has no executable bit")
    else:
        host.qemu_img.chmod(0o644)
    host.cli.instances[N] = "Stopped"
    assert host.make(**CONTENTS) == 1
    assert not host.ran
    assert f"no slot image: there is no {host.qemu_img}" in log.text
    assert "install the package qemu-utils (apt-get install qemu-utils)" in log.text
    assert host.cli.instances == {**OTHERS, N: "Stopped"}
    assert "left as it is" not in log.text


def test_an_output_with_no_directory_is_refused_before_the_build(host: ImageHost, log) -> None:
    """An output whose directory isn't there, or that is a directory, would fail only after the build: refused first."""
    host.output = host.output.parent / "absent" / "slot.qcow2"
    assert host.make() == 1
    assert f"no slot image: the output's directory, {host.output.parent}, isn't there" in log.text
    host.output = host.output.parent.parent
    assert host.make() == 1
    assert f"no slot image: the output, {host.output}, is a directory" in log.text
    assert not host.ran


def test_a_cloud_init_file_that_isnt_there_is_refused_before_the_build(host: ImageHost, log, tmp_path) -> None:
    """Without the cloud-init file there is nothing to launch from: refused before anything runs."""
    (tmp_path / "base.yaml").unlink()
    assert host.make() == 1
    assert "no slot image: could not read the cloud-init file" in log.text
    assert not host.ran


@pytest.fixture(name="command")
def fixture_command(host: ImageHost, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """
    `runnerd.py slot-image`, from the command line.

    :return: a function that runs runnerd.py with its arguments, and returns the exit code.
    """
    # main() replaces both hooks (UncaughtErrors.install): put back after the test.
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)

    def run(*arguments: str) -> int:
        monkeypatch.setattr(sys, "argv", ["runnerd.py", *arguments])
        return runnerd.main()

    assert host.ran == []
    return run


def test_slot_image_from_the_command_line(host: ImageHost, command: Callable[..., int]) -> None:
    """`runnerd.py slot-image --config <file> --output <file>` makes the image, and exits 0."""
    assert command("slot-image", "--config", host.config(**CONTENTS), "--output", str(host.output)) == 0
    assert host.output.read_bytes() == host.exported


def test_slot_image_exits_1_without_an_image(host: ImageHost, command: Callable[..., int], log) -> None:
    """The exit code is 0 only when the image is there: a run that fails exits 1."""
    host.clean_up = (0, "", "")
    assert command("slot-image", "--config", host.config(), "--output", str(host.output)) == 1
    Failed.check(host, log, None, True)


def test_slot_image_needs_an_output(host: ImageHost, command: Callable[..., int], capsys) -> None:
    """Without --output there is nowhere to write the image: a usage error, before anything runs."""
    with pytest.raises(SystemExit) as exited:
        command("slot-image", "--config", host.config())
    assert exited.value.code == 2
    assert "slot-image needs --output" in capsys.readouterr().err
    assert not host.ran


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_another_platform_is_refused_and_nothing_runs(
    host: ImageHost, command: Callable[..., int], log, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """
    On a Mac and on Windows, slot-image says that it runs on Linux only, as root, and exits 1, before it reads the
    config or runs anything: the config here isn't even a file.
    """
    monkeypatch.setattr(runnerd.sys, "platform", platform)
    assert command("slot-image", "--config", "/nonexistent/host.json", "--output", str(host.output)) == 1
    assert f"no slot image: slot-image runs on Linux only, as root: this is {platform}" in log.text
    assert command("slot-image", "--config", host.config(**CONTENTS), "--output", str(host.output)) == 1
    assert not host.ran and not host.cli.calls and not host.cli.program_calls and not host.cli.scripts
    assert not host.output.exists()


def test_another_user_than_root_is_refused_and_nothing_runs(
    host: ImageHost, command: Callable[..., int], log, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Linux, as anyone but root: refused the same way, before anything runs."""
    monkeypatch.setattr(runnerd.os, "geteuid", lambda: 1000, raising=False)
    assert command("slot-image", "--config", host.config(**CONTENTS), "--output", str(host.output)) == 1
    assert "no slot image: slot-image runs on Linux only, as root: run it as root" in log.text
    assert not host.ran
    with pytest.raises(SlotImageError, match="as root"):
        SlotImage(Config(host.config()), Multipass(M)).make(str(host.output))
    assert not host.ran


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_the_id_is_told_on_every_platform(
    host: ImageHost, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch, capsys, platform: str
) -> None:
    """slot-image-id needs no Linux and no root: it prints the ID wherever it runs, and runs nothing."""
    monkeypatch.setattr(runnerd.sys, "platform", platform)
    monkeypatch.setattr(runnerd.os, "geteuid", lambda: 1000, raising=False)
    assert command("slot-image-id", "--config", host.config(**CONTENTS)) == 0
    assert re.fullmatch(r"[0-9a-f]{64}\n", capsys.readouterr().out)
    assert not host.ran


def test_every_wait_has_its_bound_and_they_add_up_to_under_an_hour(host: ImageHost) -> None:
    """
    The slowest run that still makes an image: a leftover to delete, a launch that hangs once, a slot that doesn't stop,
    and every other wait taking all but a second of its time. Each command is given its bound, and the whole is within
    the 3540 s that SlotImage's docstring states.
    """
    slowest = {
        "list": BUILD_LIST_SECONDS - 1,
        "leftover's delete": PURGE_SECONDS - 1,
        "launch": RETRY_BUDGET_SECONDS - LAUNCH_STEP_SECONDS,
        "cloud-init": LAUNCH_STEP_SECONDS - 1,
        "ready check": LAUNCH_STEP_SECONDS - 1,
        "contents' document": CONTENTS_TRANSFER_SECONDS - 1,
        "contents' script": CONTENTS_TRANSFER_SECONDS - 1,
        "contents": CONTENTS_SECONDS - 2 * CONTENTS_TRANSFER_SECONDS,
        "build's stop": BUILD_STOP_SECONDS - 1,
        "start": SLOT_IMAGE_START_SECONDS - 1,
        "clean-up's script": CONTENTS_TRANSFER_SECONDS - 1,
        "clean-up": SLOT_IMAGE_CLEAN_SECONDS - 1,
        "stop": math.inf,
        "forced stop": SLOT_IMAGE_STOP_SECONDS - 1,
        "export": SLOT_IMAGE_EXPORT_SECONDS - 1,
        "delete": PURGE_SECONDS - 1,
    }

    def seconds(argv: List[str]) -> float:
        # What looks into the hung launch doesn't answer: ps, journalctl, multipass list, info and cloud-init status.
        if argv[0] in (PS, JOURNALCTL) or argv[1:] == ["list"] or argv[1] == "info" or argv[-1] == "--long":
            return math.inf
        return float(slowest[host.step(argv)])

    host.cli.instances[N] = "Stopped"
    host.seconds = seconds
    host.plan(N, "hang")
    assert host.make(**CONTENTS) == 0
    assert host.output.exists()
    bounds = {
        "list": {BUILD_LIST_SECONDS, DIAGNOSE_SECONDS},
        "leftover's delete": {PURGE_SECONDS},
        "launch": {LAUNCH_BUDGET_SECONDS, RETRY_BUDGET_SECONDS},
        "cloud-init": {LAUNCH_STEP_SECONDS},
        "ready check": {LAUNCH_STEP_SECONDS},
        "contents' document": {CONTENTS_TRANSFER_SECONDS},
        "contents' script": {CONTENTS_TRANSFER_SECONDS},
        "contents": {CONTENTS_SECONDS - 2 * CONTENTS_TRANSFER_SECONDS + 2},
        "build's stop": {BUILD_STOP_SECONDS},
        "start": {SLOT_IMAGE_START_SECONDS},
        "clean-up's script": {CONTENTS_TRANSFER_SECONDS},
        "clean-up": {SLOT_IMAGE_CLEAN_SECONDS},
        "stop": {SLOT_IMAGE_STOP_SECONDS},
        "forced stop": {SLOT_IMAGE_STOP_SECONDS},
        "export": {SLOT_IMAGE_EXPORT_SECONDS},
        "delete": {PURGE_SECONDS},
        "info": {DIAGNOSE_SECONDS},
        "exec": {DIAGNOSE_SECONDS},
    }
    programs = (PS, JOURNALCTL)
    given = [
        (name, timeout) for name, timeout, argv in zip(host.names(), host.timeouts, host.ran) if argv[0] not in programs
    ]
    assert [(name, timeout) for name, timeout in given if timeout not in bounds[name]] == []
    assert all(timeout == DIAGNOSE_SECONDS for timeout, argv in zip(host.timeouts, host.ran) if argv[0] in programs)
    # Each step once, at its slowest; besides them, the launch that hung, what looked into it, its slot's delete, and
    # the stop that never answered.
    hung = LAUNCH_BUDGET_SECONDS + 5 * DIAGNOSE_SECONDS + PURGE_SECONDS - 1
    expected = sum(seconds for name, seconds in slowest.items() if name != "stop") + hung + SLOT_IMAGE_STOP_SECONDS
    assert host.cli.clock == expected == 3466
    assert expected <= 3540 < 60 * 60


def test_the_bounds_in_the_docstring_add_up() -> None:
    """
    The constants add up to the bounds SlotImage's docstring states: the build within 1350 s with no hang and 1950 s
    when the launch hangs once, what follows it within 1590 s, and the whole within 3540 s.
    """
    before = BUILD_LIST_SECONDS + PURGE_SECONDS
    launch = LAUNCH_BUDGET_SECONDS + 2 * LAUNCH_STEP_SECONDS
    again = RETRY_BUDGET_SECONDS + 2 * LAUNCH_STEP_SECONDS
    after_hang = 5 * DIAGNOSE_SECONDS + PURGE_SECONDS + DIAGNOSE_SECONDS
    finish = CONTENTS_SECONDS + BUILD_STOP_SECONDS
    assert before + launch + finish == 1350
    assert before + launch + after_hang + again + finish == 1950
    after = (
        SLOT_IMAGE_START_SECONDS
        + CONTENTS_TRANSFER_SECONDS
        + SLOT_IMAGE_CLEAN_SECONDS
        + 2 * SLOT_IMAGE_STOP_SECONDS
        + SLOT_IMAGE_EXPORT_SECONDS
        + PURGE_SECONDS
    )
    assert after == 1590
    assert 1950 + after == 3540 < 60 * 60
    assert LAUNCH_REPORT_SECONDS == 30
    docstring = " ".join(SlotImage.__doc__.split())
    for bound in ("1350 s", "1950 s", "300 s", "30 s", "120 s each", "600 s", "1590 s", "3540 s"):
        assert bound in docstring
    # The README's steps: the leftover, the build, the boot and the clean-up, the stop, the export, the delete.
    readme = " ".join((REPOSITORY / "README.md").read_text(encoding="utf-8").split())
    steps = {
        "that an earlier run left: 150 s at most": before,
        "1800 s at most; 187 s on EC2": launch + after_hang + again + finish,
        "and cleans it (below): 630 s at most": SLOT_IMAGE_START_SECONDS
        + CONTENTS_TRANSFER_SECONDS
        + SLOT_IMAGE_CLEAN_SECONDS,
        "240 s at most; 17 s on EC2": 2 * SLOT_IMAGE_STOP_SECONDS,
        "`<output>.partial`: 600 s at most": SLOT_IMAGE_EXPORT_SECONDS,
        "It deletes the slot, 120 s at most": PURGE_SECONDS,
    }
    for said, seconds in steps.items():
        assert said in readme and f"{seconds} s" in said
    assert sum(steps.values()) == 3540
    assert f"If the slot doesn't stop in {SLOT_IMAGE_STOP_SECONDS} s, it is forced off" in readme
    assert "a run ends within 3540 s (59 minutes)" in readme


def test_the_readme_has_the_slot_image() -> None:
    """
    The README says what a host needs for the image, and where: qemu-utils in the Linux setup, slot.yaml among the
    files and where it goes on a host, the two commands, the slot's name, and the clean-up's last line.
    """
    readme = (REPOSITORY / "README.md").read_text(encoding="utf-8")
    setup = readme.split("## Setup: Linux", 1)[1].split("### What goes where on a Linux host", 1)[0]
    assert "/usr/bin/apt-get install -y qemu-utils" in setup
    where = readme.split("### What goes where on a Linux host", 1)[1].split("## The slot image", 1)[0]
    assert "`slot.yaml`" in where and "`qemu-utils`" in where
    assert "| `slot.yaml` |" in readme.split("## Files", 1)[1]
    image = " ".join(readme.split("## The slot image", 1)[1].split("## Operating", 1)[0].split())
    assert "`runnerd.py slot-image --config <file> --output <file>`" in image
    assert "`runnerd.py slot-image-id --config <file>`" in image
    assert f"names the slot `{SLOT_IMAGE_NAME}`" in image
    assert f"the last line it printed is `{SLOT_CLEANED}`" in image
    assert f"`{runnerd.QEMU_IMG}`" in image
    assert '"cloud_init": "/root/runnerd/slot.yaml"' in image
    assert "No GitHub token" in image and "No key" in image
