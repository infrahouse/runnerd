"""Tests for Multipass.state() and status: a failed command is never read as a missing instance."""

import json

import pytest

from runnerd import Config, Multipass, MultipassError, status


def test_state_of_an_instance(cli):
    """state() is the instance's state from multipass list."""
    cli.instances = {"mac-1": "Running", "mac-2": "Stopped"}
    assert Multipass("multipass").state("mac-2") == "Stopped"
    assert cli.commands("list") == [["list", "--format", "json"]]


def test_state_of_a_missing_instance(cli):
    """An instance multipass list doesn't name doesn't exist: state() is None."""
    cli.instances = {"mac-1": "Running"}
    assert Multipass("multipass").state("mac-2") is None


def test_state_when_multipass_fails(cli):
    """A failed multipass list is a MultipassError, not None: the instance may well exist."""
    cli.instances = {"mac-1": "Running"}
    cli.failures["list"] = (2, "list failed: cannot connect to the multipass socket")
    with pytest.raises(MultipassError, match="cannot connect"):
        Multipass("multipass").state("mac-1")


@pytest.mark.parametrize(
    "listing",
    [
        {"errors": []},
        {"list": {}},
        {"list": "mac-1"},
        {"list": [{"name": "x"}]},
        {"list": [{"name": "mac-1", "state": None}]},
        {"list": [{"name": None, "state": "Running"}]},
        {"list": [{"name": "mac-2", "state": "Running"}, "mac-1"]},
    ],
)
def test_state_when_list_is_malformed(cli, listing):
    """
    JSON that isn't a list of instances, each with a name and a state, is a MultipassError: a slot it doesn't name, or
    names without a state, may well exist.
    """
    cli.list_stdout = json.dumps(listing)
    with pytest.raises(MultipassError, match="printed something unexpected"):
        Multipass("multipass").state("mac-1")


@pytest.mark.parametrize("stdout", ["", "not json", "[]"])
def test_state_when_list_prints_something_else(cli, stdout):
    """Output that isn't multipass list's JSON is a MultipassError, not a missing instance."""
    cli.list_stdout = stdout
    with pytest.raises(MultipassError, match="printed something unexpected"):
        Multipass("multipass").state("mac-1")


def test_delete_when_multipass_fails(cli):
    """delete() doesn't carry on as if the instance were gone when multipass can't say."""
    cli.instances = {"mac-1": "Running"}
    cli.failures["list"] = (2, "list failed: timeout")
    with pytest.raises(MultipassError):
        Multipass("multipass").delete("mac-1")
    assert not cli.commands("delete")


def test_status(cli, config_path, capsys):
    """status prints every slot's state, and absent for a slot that doesn't exist, from one multipass list."""
    cli.instances = {"mac-1": "Running", "other": "Stopped"}
    assert status(Config(config_path()), Multipass("multipass")) == 0
    assert capsys.readouterr().out.split() == ["mac-1", "Running", "mac-2", "absent"]
    assert len(cli.commands("list")) == 1


def test_status_when_multipass_fails(cli, config_path, capsys):
    """When multipass can't list the instances, status fails instead of reporting every slot absent."""
    cli.failures["list"] = (2, "list failed")
    with pytest.raises(MultipassError):
        status(Config(config_path()), Multipass("multipass"))
    assert "absent" not in capsys.readouterr().out
