"""Tests for the host's settings: Config, and the sizes dynamic_memory takes."""

import pytest

from runnerd import Config, megabytes, parse_dynamic_memory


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
