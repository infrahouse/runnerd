"""A stand-in for the multipass executable, shared by the tests of runnerd.Multipass."""

import json
import subprocess
from typing import Dict, List, Optional, Tuple

import pytest

import runnerd


class FakeMultipassCLI:
    """
    Answers the subprocess.run calls runnerd.Multipass makes, from a dict of instances and their states.

    Like Multipass, it stops only a Running instance unless --force is given; with refuse_graceful_stop, it doesn't
    stop a Running one either (an unresponsive VM, say). A command word in failures fails with the exit code and
    message given there; list_stdout, when set, replaces list's output.
    """

    def __init__(self) -> None:
        self.instances: Dict[str, str] = {}
        self.calls: List[List[str]] = []
        # Each call's keyword arguments to subprocess.run (cwd, timeout, ...), in the order of calls.
        self.options: List[dict] = []
        self.failures: Dict[str, Tuple[int, str]] = {}
        self.list_stdout: Optional[str] = None
        self.exec_stdout = ""
        self.refuse_graceful_stop = False

    def commands(self, word: str) -> List[List[str]]:
        """
        The calls of one multipass command.

        :param word: the command, such as stop.
        :return: each such call's arguments, the command word first.
        """
        return [call for call in self.calls if call[0] == word]

    def run(self, argv: List[str], **kwargs) -> subprocess.CompletedProcess:
        """
        subprocess.run, for multipass.

        :param argv: the multipass path and its arguments.
        :param kwargs: subprocess.run's options, recorded in options.
        :return: what multipass would have returned.
        """
        args = list(argv[1:])
        self.calls.append(args)
        self.options.append(kwargs)
        word = args[0]
        if word in self.failures:
            code, message = self.failures[word]
            return subprocess.CompletedProcess(argv, code, "", message)
        if word == "list":
            listing = [
                {"name": name, "state": state, "ipv4": [], "release": "24.04 LTS"}
                for name, state in self.instances.items()
            ]
            stdout = self.list_stdout if self.list_stdout is not None else json.dumps({"list": listing})
            return subprocess.CompletedProcess(argv, 0, stdout, "")
        if word == "stop":
            name = args[-1]
            if "--force" not in args and (self.instances.get(name) != "Running" or self.refuse_graceful_stop):
                return subprocess.CompletedProcess(argv, 2, "", f"stop failed: {name} didn't stop")
            self.instances[name] = "Stopped"
        if word == "delete":
            self.instances.pop(args[-1], None)
        if word == "exec":
            return subprocess.CompletedProcess(argv, 0, self.exec_stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture(name="cli")
def fixture_cli(monkeypatch) -> FakeMultipassCLI:
    """
    A FakeMultipassCLI that runnerd's subprocess.run calls go to, for the test's duration.

    :return: the stand-in, for the test to set up and inspect.
    """
    fake = FakeMultipassCLI()
    monkeypatch.setattr(runnerd.subprocess, "run", fake.run)
    return fake
