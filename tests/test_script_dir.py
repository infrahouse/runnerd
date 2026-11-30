"""Tests for the host directory that holds the runner's script: made only when a runner needs it, and removed."""

import json
import os
import sys
import threading

import pytest

import runnerd
from runnerd import RUNNER_SCRIPT, Multipass, main


class FakeSession:
    """What subprocess.Popen returns for a runner's multipass exec session: still running, with no output."""

    stdout: list = []

    def poll(self):
        """Still running."""
        return None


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


def test_runner_makes_the_script_once_and_close_removes_it(cli, made_dirs, monkeypatch):
    """The first runner writes the script, with Unix line endings, and transfers it from there; close() removes it."""
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda *args, **kwargs: FakeSession())
    multipass = Multipass("multipass")
    multipass.runner("mac-1", "jit")
    multipass.runner("mac-2", "jit")
    assert len(made_dirs) == 1
    with open(os.path.join(made_dirs[0], "runner.sh"), "rb") as script:
        assert script.read() == RUNNER_SCRIPT.encode()
    transfers = [options["cwd"] for call, options in zip(cli.calls, cli.options) if call[0] == "transfer"]
    assert transfers == [made_dirs[0], made_dirs[0]]
    assert cli.commands("transfer")[0] == ["transfer", "runner.sh", "mac-1:/tmp/runner.sh"]
    multipass.close()
    assert not os.path.exists(made_dirs[0])
    multipass.close()


def test_status_leaves_no_directory(cli, made_dirs, monkeypatch, tmp_path, capsys):
    """runnerd status, start to finish, makes no directory."""
    config = tmp_path / "mac.json"
    raw = {"org": "o", "host": "mac", "multipass": "m", "slots": 1, "labels": ["ci"], "token_file": "/dev/null"}
    config.write_text(json.dumps(raw), encoding="utf-8")
    cli.instances = {"mac-1": "Stopped"}
    monkeypatch.setattr(sys, "argv", ["runnerd.py", "status", "--config", str(config)])
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    assert main() == 0
    assert "mac-1" in capsys.readouterr().out
    assert not made_dirs
