"""Tests for how the runner's script reaches a slot: streamed through multipass transfer, with no file on the host."""

import pytest

import runnerd
from runnerd import RUNNER_SCRIPT, Multipass, MultipassError


class FakeSession:
    """What subprocess.Popen returns for a runner's multipass exec session: still running, with no output."""

    stdout: list = []

    def poll(self):
        """Still running."""
        return None

    def terminate(self):
        """Nothing to end."""


def test_runner_streams_the_script(cli, monkeypatch):
    """
    runner() sends the script on multipass transfer's standard input ("-"), as bytes with Unix line endings: there is
    no host file for a transfer to hold open, or for runnerd to remove.
    """
    started = []
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or FakeSession())
    Multipass("multipass").runner("mac-1", "jit")
    assert cli.commands("transfer") == [["transfer", "-", "mac-1:/tmp/runner.sh"]]
    options = cli.options[cli.calls.index(["transfer", "-", "mac-1:/tmp/runner.sh"])]
    assert options["input"] == RUNNER_SCRIPT.encode()
    assert b"\r" not in options["input"]
    assert "cwd" not in options
    assert len(started) == 1


def test_runner_when_the_transfer_fails(cli, monkeypatch):
    """A transfer that fails is a MultipassError, which the slot retries; no session starts."""
    started = []
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or FakeSession())
    cli.failures["transfer"] = (2, "transfer failed: cannot connect to the multipass socket")
    with pytest.raises(MultipassError, match="cannot connect"):
        Multipass("multipass").runner("mac-1", "jit")
    assert not started


def test_other_commands_get_an_empty_standard_input(cli):
    """Every other multipass command reads an empty standard input: multipass exec on Windows never closes it."""
    cli.instances = {"mac-1": "Running"}
    Multipass("multipass").state("mac-1")
    assert cli.options[0]["input"] == b""
