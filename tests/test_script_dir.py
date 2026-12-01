"""Tests for the host directory that holds the runner's script: made only when a runner needs it, and removed."""

import os
import sys
import threading

import pytest

import runnerd
from runnerd import RUNNER_SCRIPT, Multipass, MultipassError, main


class FakeSession:
    """What subprocess.Popen returns for a runner's multipass exec session: still running, with no output."""

    stdout: list = []

    def poll(self):
        """Still running."""
        return None

    def terminate(self):
        """Nothing to end."""


@pytest.fixture(name="made_dirs")
def fixture_made_dirs(monkeypatch, tmp_path):
    """
    Records the directories runnerd makes with tempfile.mkdtemp, which go under tmp_path.

    :return: the list of directories made, in order.
    """
    made = []

    def mkdtemp(prefix):
        path = tmp_path / f"{prefix}{len(made)}"
        path.mkdir()
        made.append(str(path))
        return str(path)

    monkeypatch.setattr(runnerd.tempfile, "mkdtemp", mkdtemp)
    return made


def test_nothing_made_until_a_runner_needs_it(cli, made_dirs):
    """Making a Multipass and asking it things leaves no directory behind."""
    cli.instances = {"mac-1": "Stopped"}
    multipass = Multipass("multipass")
    multipass.state("mac-1")
    multipass.close()
    assert not made_dirs


def test_runner_makes_the_script_once_and_close_removes_it(cli, made_dirs, monkeypatch, tmp_path):
    """
    The first runner writes the script, with Unix line endings, and each transfers it by a relative path from the
    directory above (so that a transfer running in it can't keep Windows from removing it); close() removes it.
    """
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda *args, **kwargs: FakeSession())
    multipass = Multipass("multipass")
    multipass.runner("mac-1", "jit")
    multipass.runner("mac-2", "jit")
    assert len(made_dirs) == 1
    with open(os.path.join(made_dirs[0], "runner.sh"), "rb") as script:
        assert script.read() == RUNNER_SCRIPT.encode()
    transfers = [(call, options["cwd"]) for call, options in zip(cli.calls, cli.options) if call[0] == "transfer"]
    assert transfers == [
        (["transfer", "runnerd-0/runner.sh", "mac-1:/tmp/runner.sh"], str(tmp_path)),
        (["transfer", "runnerd-0/runner.sh", "mac-2:/tmp/runner.sh"], str(tmp_path)),
    ]
    assert os.path.isfile(os.path.join(str(tmp_path), "runnerd-0/runner.sh"))
    multipass.close()
    assert not os.path.exists(made_dirs[0])
    multipass.close()


def test_status_leaves_no_directory(cli, made_dirs, monkeypatch, config_path, capsys):
    """runnerd status, start to finish, makes no directory."""
    config = config_path(slots=1)
    cli.instances = {"mac-1": "Stopped"}
    monkeypatch.setattr(sys, "argv", ["runnerd.py", "status", "--config", config])
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    assert main() == 0
    assert "mac-1" in capsys.readouterr().out
    assert not made_dirs


def test_a_failed_write_leaves_no_directory(cli, made_dirs, monkeypatch):
    """When the script can't be written, the directory just made is removed, and the runner fails with a retry."""

    def disk_full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runnerd, "open", disk_full, raising=False)
    multipass = Multipass("multipass")
    with pytest.raises(MultipassError, match="No space left"):
        multipass.runner("mac-1", "jit")
    assert len(made_dirs) == 1
    assert not os.path.exists(made_dirs[0])
    assert not cli.commands("transfer")
    multipass.close()


def test_no_directory_after_close(cli, made_dirs):
    """A slot thread still running after close() (a second stop signal) makes no new directory, and no runner."""
    multipass = Multipass("multipass")
    multipass.close()
    with pytest.raises(MultipassError, match="exiting"):
        multipass.runner("mac-1", "jit")
    assert not made_dirs
    assert not cli.commands("transfer")
