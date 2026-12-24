"""
Tests for the slot image (SlotImage): the ID that names an image by what goes into it.

None of them needs a VM, Multipass, root or a network: the ID is told from the config and the cloud-init file alone.
"""

import hashlib
import json
import pathlib
import re
import subprocess
import sys
from typing import Callable, Dict

import pytest
from conftest import BASE_SETTINGS, FakeMultipassCLI
from test_slot_contents import CONTENTS, RELEASE, Release

import runnerd
from runnerd import Config, SlotImage, SlotImageError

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
    return lambda **settings: SlotImage(Config(image_config(**settings))).image_id()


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
    no byte of the image: hosts that differ in those share one image.
    """
    assert image_id(**settings) == image_id()


def test_a_fingerprint_in_either_case_is_one_id(image_id: Callable[..., str]) -> None:
    """Config reads a key's fingerprint in either case as the same fingerprint: the ID is the same."""
    lowercase = Release.changed(key_fingerprint=RELEASE["key_fingerprint"].lower())
    assert image_id(apt_repositories=[lowercase]) == image_id(apt_repositories=[RELEASE])


def test_the_order_of_the_configs_keys_and_its_white_space_leave_the_id(
    image_config: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    """The same settings, their keys in another order and the file laid out otherwise, are the same image."""
    path = pathlib.Path(image_config(disk="30G", **CONTENTS))
    before = SlotImage(Config(str(path))).image_id()
    raw: Dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    raw["apt_repositories"] = [dict(reversed(list(RELEASE.items())))]
    shuffled = tmp_path / "shuffled.json"
    shuffled.write_text(json.dumps(dict(reversed(list(raw.items()))), indent=8) + "\n\n", encoding="utf-8")
    assert list(json.loads(shuffled.read_text(encoding="utf-8"))) == list(reversed(list(raw)))
    assert SlotImage(Config(str(shuffled))).image_id() == before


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
    assert len(printed) == 2 and printed[0] == printed[1] == SlotImage(no_file).image_id()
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
    assert result.stdout.strip() == SlotImage(Config(config)).image_id()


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
