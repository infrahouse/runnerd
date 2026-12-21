"""Tests for the host's settings: Config, the sizes dynamic_memory takes, and the example configs."""

import json
import pathlib
import re
from typing import Callable

import pytest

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
    """Each example config is one runnerd takes."""
    config = Config(str(REPOSITORY / example))
    assert config.slot_names()[0] == f"{config.host}-1"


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
    assert [repository._asdict() for repository in contents.apt_repositories] == [
        {
            "name": "infrahouse-release",
            "url": "https://release-noble.infrahouse.com/",
            "suite": "noble",
            "components": ["main"],
            "key_url": "https://release-noble.infrahouse.com/DEB-GPG-KEY-release-noble.infrahouse.com",
            "key_fingerprint": "F251F649638B680236DCF9BB8FF1CE88CA0D5F6D",
        }
    ]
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
