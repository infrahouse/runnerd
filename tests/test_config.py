"""Tests for the host's settings: Config, the sizes dynamic_memory takes, and the example configs."""

import json
import pathlib
import re
from typing import Callable

import pytest
from test_slot_contents import RELEASE

from runnerd import Config, megabytes, parse_dynamic_memory

REPOSITORY = pathlib.Path(__file__).parent.parent


def test_config_defaults(config_path, tmp_path):
    """Keys left out get the defaults the README lists."""
    config = Config(config_path())
    assert (config.cpus, config.memory, config.disk, config.image) == (4, "16G", "60G", "noble")
    assert config.runner_group_id == 1
    assert config.require_ac_power is False
    assert config.reset == "snapshot"
    assert config.dynamic_memory is None
    assert config.cloud_init == str(tmp_path / "base.yaml")
    assert config.slot_names() == ["mac-1", "mac-2"]


def test_cloud_init_by_its_full_path(config_path: Callable[..., str], tmp_path: pathlib.Path) -> None:
    """
    cloud_init is relative to the config file, or a full path: for a config that isn't beside base.yaml, as on a Linux
    host, whose config is in /etc/runnerd.
    """
    elsewhere = str(tmp_path / "elsewhere" / "base.yaml")
    assert Config(config_path(cloud_init=elsewhere)).cloud_init == elsewhere
    beside = Config(config_path(cloud_init="slots/base.yaml")).cloud_init
    assert pathlib.Path(beside) == tmp_path / "slots" / "base.yaml"


@pytest.mark.parametrize("example", ["mac.json", "windows.json", "ec2.json"])
def test_example_configs_load(example: str) -> None:
    """Each example config is one runnerd takes. None names a runner_prefix: its host names its runners."""
    config = Config(str(REPOSITORY / example))
    assert config.slot_names()[0] == f"{config.host}-1"
    assert "runner_prefix" not in json.loads((REPOSITORY / example).read_text(encoding="utf-8"))
    assert config.runner_prefix == config.host


def test_ec2_example() -> None:
    """
    ec2.json, the example for an EC2 host: 3 slots of 2 vCPUs and 4G, which is what EC2 ran on m7i-flex.xlarge; the
    labels of a pool that takes over the jobs of runners registered the usual way; the runner App's token from
    ih-github, with placeholders for the App's ID and its key's ARN; and base.yaml by its full path, under root's home,
    where the Multipass snap can read it.
    """
    config = Config(str(REPOSITORY / "ec2.json"))
    assert (config.slots, config.cpus, config.memory, config.image) == (3, 2, "4G", "noble")
    assert config.labels == ["self-hosted", "Linux", "X64", "noble", "ci"]
    assert config.multipass == "/snap/bin/multipass"
    assert config.token_file is None
    assert config.token_command == [
        "/usr/local/bin/ih-github",
        "runner-app-token",
        "--app-id",
        "<github_app_id>",
        "--kms-key-arn",
        "<github_app_kms_key_arn>",
        "--org",
        config.org,
    ]
    assert config.reset == "snapshot"
    raw = json.loads((REPOSITORY / "ec2.json").read_text(encoding="utf-8"))
    assert raw["cloud_init"] == "/root/runnerd/base.yaml"


def test_ec2_example_contents() -> None:
    """
    ec2.json's slots get what InfraHouse's runners in AWS have beyond base.yaml, but infrahouse-puppet-data (the host's
    own Puppet data): Ubuntu's packages, and the release repository's, with the repository and its key's fingerprint.
    It pre-pulls no image: the rollout's canary decides which.
    """
    contents = Config(str(REPOSITORY / "ec2.json")).contents
    assert contents.packages == [
        "debhelper",
        "devscripts",
        "golang",
        "net-tools",
        "nodejs",
        "python3-virtualenv",
        "reprepro",
        "s3fs",
        "skeema",
        "sysstat",
        "yamllint",
        "awscli",
        "infrahouse-toolkit",
        "osv-scanner",
        "packer",
        "trivy",
    ]
    assert "infrahouse-puppet-data" not in contents.packages
    assert [repository._asdict() for repository in contents.apt_repositories] == [RELEASE]
    assert contents.prepull_images == []


@pytest.mark.parametrize("example", ["mac.json", "windows.json"])
def test_workstation_examples_prepull_postgres(example: str) -> None:
    """The workstation examples pre-pull postgres:18, as base.yaml did before the contents were the config's."""
    contents = Config(str(REPOSITORY / example)).contents
    assert contents.prepull_images == ["postgres:18"]
    assert (contents.packages, contents.apt_repositories) == ([], [])


@pytest.mark.parametrize("example", ["mac.json", "windows.json", "ec2.json"])
def test_no_example_names_an_app_or_an_account(example: str) -> None:
    """No example config holds a GitHub App's ID, an AWS account's ID or an ARN: a run of 7 digits or more."""
    text = (REPOSITORY / example).read_text(encoding="utf-8")
    assert not re.search(r"[0-9]{7,}", text)
    assert "arn:aws" not in text


def test_base_yaml_keeps_no_pool_contents() -> None:
    """base.yaml pre-pulls no image any more: the config names them. It still writes the AWS SDKs' region."""
    text = (REPOSITORY / "base.yaml").read_text(encoding="utf-8")
    assert "PREPULL_IMAGES" not in text and "docker pull" not in text and "postgres" not in text
    assert "printf '[default]\\nregion = us-west-1\\n' > /home/runner/.aws/config" in text


def test_base_yaml_sets_utc() -> None:
    """A slot's clock is UTC, whatever the host's time zone: base.yaml sets it."""
    lines = (REPOSITORY / "base.yaml").read_text(encoding="utf-8").splitlines()
    assert "timezone: Etc/UTC" in lines


def test_slot_yaml_installs_nothing() -> None:
    """
    slot.yaml, the cloud-init file of slots made from the slot image, is the one that worked on EC2: UTC, and the last
    stage of cloud-init without the module that installs packages. It sets up nothing itself: no packages, no files, no
    commands, no users.
    """
    lines = (REPOSITORY / "slot.yaml").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#cloud-config"
    settings = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert settings == [
        "timezone: Etc/UTC",
        "cloud_final_modules:",
        "  - write_files_deferred",
        "  - scripts_vendor",
        "  - scripts_per_once",
        "  - scripts_per_boot",
        "  - scripts_per_instance",
        "  - scripts_user",
        "  - ssh_authkey_fingerprints",
        "  - keys_to_console",
        "  - install_hotplug",
        "  - final_message",
    ]


def test_slot_yaml_says_why_it_exists() -> None:
    """slot.yaml's comments say what it is for: Multipass's own data would have every slot install a package."""
    comments = " ".join(
        line.lstrip("# ")
        for line in (REPOSITORY / "slot.yaml").read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
    )
    assert "Multipass's own cloud-init data has every slot install a package at its first boot" in comments
    assert "the image already has all that base.yaml sets up" in comments


@pytest.mark.parametrize(
    "settings, message",
    [
        ({"slots": 0}, "slots must be at least 1"),
        ({"labels": []}, "labels must name at least one label"),
        ({"token_command": ["true"]}, "exactly one of token_command and token_file"),
        ({"token_file": None}, "exactly one of token_command and token_file"),
        ({"reset": "rebuild"}, "reset is snapshot or relaunch"),
    ],
)
def test_config_rejects(config_path, settings, message):
    """Settings runnerd can't work with are refused when the config loads."""
    with pytest.raises(ValueError, match=message):
        Config(config_path(**settings))


def test_runner_prefix_left_out_is_the_host(config_path: Callable[..., str]) -> None:
    """Without runner_prefix, host names the runners, as it did before the key."""
    config = Config(config_path())
    assert (config.host, config.runner_prefix) == ("mac", "mac")


def test_runner_prefix_leaves_the_slots_names(config_path: Callable[..., str]) -> None:
    """runner_prefix names the runners alone: the slots, which are an image's instances, keep host's names."""
    config = Config(config_path(runner_prefix="i-0123456789abcdef0"))
    assert config.runner_prefix == "i-0123456789abcdef0"
    assert config.slot_names() == ["mac-1", "mac-2"]


@pytest.mark.parametrize("key", ["host", "runner_prefix"])
@pytest.mark.parametrize("name", ["m", "7", "Mac", "mac-", "mac-1", "mac.example_com", "i-0123456789abcdef0", "m" * 53])
def test_names_a_runner_can_have(config_path: Callable[..., str], key: str, name: str) -> None:
    """Letters, digits and ._-, the first a letter or digit: host and runner_prefix take them, up to the length."""
    assert getattr(Config(config_path(**{key: name})), key) == name


@pytest.mark.parametrize("key", ["host", "runner_prefix"])
@pytest.mark.parametrize(
    "name",
    ["", " ", "mac 1", " mac", "mac\n", "-mac", ".mac", "_mac", "mac/1", "mac:1", "m\u00e4c", "mac-\u0661", 5, ["mac"]],
)
def test_names_a_runner_cant_have(config_path: Callable[..., str], key: str, name: object) -> None:
    """Anything but a string of those characters is refused when the config loads, and the error names the key."""
    with pytest.raises(ValueError, match=f"^{key}: .* isn't a name"):
        Config(config_path(**{key: name}))


@pytest.mark.parametrize("key", ["host", "runner_prefix"])
@pytest.mark.parametrize("slots, longest", [(1, 53), (9, 53), (10, 52), (100, 51)])
def test_longest_runner_name(config_path: Callable[..., str], key: str, slots: int, longest: int) -> None:
    """
    The longest runner name, the last slot's (<runner_prefix>-<slots>-<8 hex>), has 64 characters at most: how long
    host and runner_prefix may be depends on the number of slots.
    """
    Config(config_path(slots=slots, **{key: "m" * longest}))
    with pytest.raises(ValueError, match=f"^{key}: .* {longest} at most"):
        Config(config_path(slots=slots, **{key: "m" * (longest + 1)}))


def test_null_runner_prefix_is_refused(config_path: Callable[..., str]) -> None:
    """
    A runner_prefix of null isn't one left out: whatever wrote it had no name for the host. Taken for host, it would
    have the hosts of one image remove each other's runners.
    """
    path = pathlib.Path(config_path())
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "runner_prefix": None}), "utf-8")
    with pytest.raises(ValueError, match="^runner_prefix: None isn't a name"):
        Config(str(path))


def test_token_from_file(config_path, tmp_path):
    """The token is read from the file, without surrounding whitespace."""
    token_file = tmp_path / "padded-token"
    token_file.write_text("  secret\n", encoding="utf-8")
    assert Config(config_path(token_file=str(token_file))).token() == "secret"


@pytest.mark.parametrize("size, expected", [("512M", 512), ("4G", 4096), ("4gb", 4096), (" 2 G ", 2048)])
def test_megabytes(size, expected):
    """Sizes take M or G, with an optional B, in either case."""
    assert megabytes(size) == expected


@pytest.mark.parametrize("size", ["4T", "G", "-1G", "1.5G"])
def test_megabytes_rejects(size):
    """Anything but a whole number of megabytes or gigabytes is refused."""
    with pytest.raises(ValueError, match="is not a size"):
        megabytes(size)


def test_dynamic_memory():
    """dynamic_memory's sizes come back in megabytes, with buffer 20 if left out."""
    parsed = parse_dynamic_memory({"minimum": "2G", "startup": "4G", "maximum": "16G"})
    assert parsed == {"minimum": 2048, "startup": 4096, "maximum": 16384, "buffer": 20}


@pytest.mark.parametrize(
    "raw, message",
    [
        ({"minimum": "2G", "startup": "4G"}, "missing maximum"),
        ({"minimum": "8G", "startup": "4G", "maximum": "16G"}, "minimum <= startup <= maximum"),
        ({"minimum": "2G", "startup": "4G", "maximum": "16G", "buffer": 4}, "from 5 to 2000"),
    ],
)
def test_dynamic_memory_rejects(raw, message):
    """Inconsistent Dynamic Memory settings are refused."""
    with pytest.raises(ValueError, match=message):
        parse_dynamic_memory(raw)
