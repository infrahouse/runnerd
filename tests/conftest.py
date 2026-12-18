"""Shared by the tests: host configs, a stand-in for the multipass executable, and nft's listing of the slots' rules."""

import json
import pathlib
import subprocess
from typing import Callable, Dict, List, Optional, Set, Tuple

import pytest

import runnerd

# The settings every test config starts from: two slots, mac-1 and mac-2.
BASE_SETTINGS = {"org": "example", "host": "mac", "multipass": "multipass", "slots": 2, "labels": ["ci"]}
# What `nft --json list ruleset` printed after runnerd-slot-rules had loaded linux/*.nft: nftables 1.0.9 on Ubuntu
# 24.04, kernel 7.0.0-1021-aws. by-name.json has the rule between slots by the bridge's name (slots-bridge-name.nft),
# by-ports.json by the ports' names (slots-bridge-ports.nft).
NFT_LISTINGS = pathlib.Path(__file__).parent / "nft"


def nft_ruleset(between_slots: str = "name") -> dict:
    """
    The kernel's ruleset with the slots' rules loaded, as nft lists it in JSON.

    :param between_slots: name or ports: which of the two rules between slots is loaded.
    :return: nft's listing, parsed: the caller's own copy, to take objects out of.
    """
    return json.loads((NFT_LISTINGS / f"by-{between_slots}.json").read_text(encoding="utf-8"))


@pytest.fixture(name="config_path")
def fixture_config_path(tmp_path) -> Callable[..., str]:
    """
    Writes host configs into tmp_path.

    :return: a function that writes BASE_SETTINGS, updated with its keyword arguments (None removes a key), and
        returns the file's path. Its token_file holds the token "secret".
    """
    token_file = tmp_path / "token"
    token_file.write_text("secret\n", encoding="utf-8")

    def write(**settings) -> str:
        raw = {**BASE_SETTINGS, "token_file": str(token_file), **settings}
        path = tmp_path / "host.json"
        path.write_text(json.dumps({key: value for key, value in raw.items() if value is not None}), encoding="utf-8")
        return str(path)

    return write


class FakeMultipassCLI:  # pylint: disable=too-many-instance-attributes
    """
    Answers the subprocess.run calls runnerd.Multipass makes, from a dict of instances and their states.

    Like Multipass, it stops only a Running instance unless --force is given; with refuse_graceful_stop, it doesn't
    stop a Running one either (an unresponsive VM, say). A command word in failures fails with the exit code and
    message given there, and one in hanging times out, as a multipassd that doesn't answer makes it; list_stdout, when
    set, replaces list's output. A command word in handlers is answered by its function instead, from the command's
    arguments: as the rest of a VM (its boot, its files) would answer it, say.

    It answers runnerd's PowerShell scripts too (Windows), with what powershell, a function of the script, returns or
    raises, and records each script in scripts. Another program in programs (ps, journalctl), by its path, is answered
    by its function, from its arguments, and recorded in program_calls. nft (Linux) is one of them from the start: it
    prints ruleset, which has the slots' rules loaded unless a test changes it.

    Time passes only as the commands take it: takes, a function of a command's whole argv and its timeout, says how
    many seconds the command takes (none by default), and one that takes its timeout or longer hangs. clock adds up the
    seconds taken, a hung command's timeout included: a test can make it runnerd's time.monotonic.
    """

    def __init__(self) -> None:
        self.instances: Dict[str, str] = {}
        self.calls: List[List[str]] = []
        # Each call's keyword arguments to subprocess.run (cwd, timeout, ...), in the order of calls.
        self.options: List[dict] = []
        self.failures: Dict[str, Tuple[int, str]] = {}
        self.hanging: Set[str] = set()
        self.list_stdout: Optional[str] = None
        self.handlers: Dict[str, Callable[[List[str]], Tuple[int, str, str]]] = {}
        self.exec_stdout = ""
        self.refuse_graceful_stop = False
        self.scripts: List[str] = []
        self.powershell: Callable[[str], subprocess.CompletedProcess] = lambda _script: subprocess.CompletedProcess(
            [], 0, "", ""
        )
        self.ruleset: dict = nft_ruleset()
        self.programs: Dict[str, Callable[[List[str]], Tuple[int, str, str]]] = {runnerd.NFT: self.nft}
        self.program_calls: List[List[str]] = []
        self.takes: Callable[[List[str], Optional[float]], float] = lambda _argv, _timeout: 0.0
        self.clock = 0.0

    def commands(self, word: str) -> List[List[str]]:
        """
        The calls of one multipass command.

        :param word: the command, such as stop.
        :return: each such call's arguments, the command word first.
        """
        return [call for call in self.calls if call[0] == word]

    def nft(self, _args: List[str]) -> Tuple[int, str, str]:
        """
        nft --json list ruleset.

        :return: exit code 0, ruleset as JSON, and no standard error.
        """
        return 0, json.dumps(self.ruleset), ""

    def run(self, argv: List[str], **kwargs) -> subprocess.CompletedProcess:
        """
        subprocess.run, for multipass.

        :param argv: the multipass path and its arguments.
        :param kwargs: subprocess.run's options, recorded in options.
        :return: what multipass would have returned.
        """
        if argv[0] == runnerd.POWERSHELL:
            self.scripts.append(argv[-1])
            answer = self.powershell(argv[-1])
            return subprocess.CompletedProcess(argv, answer.returncode, answer.stdout, answer.stderr)
        args = list(argv[1:])
        if argv[0] in self.programs:
            self.program_calls.append(list(argv))
        else:
            self.calls.append(args)
            self.options.append(kwargs)
        timeout = kwargs.get("timeout")
        took = self.takes(list(argv), timeout)
        if (argv[0] not in self.programs and args[0] in self.hanging) or (timeout is not None and took >= timeout):
            self.clock += timeout or 0
            raise subprocess.TimeoutExpired(argv, timeout)
        self.clock += took
        if argv[0] in self.programs:
            code, stdout, stderr = self.programs[argv[0]](args)
        else:
            code, stdout, stderr = self.answer(args)
        if not kwargs.get("text"):
            # runnerd reads multipass's output as bytes, as subprocess gives it without text=True.
            return subprocess.CompletedProcess(argv, code, stdout.encode(), stderr.encode())
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def answer(self, args: List[str]) -> Tuple[int, str, str]:
        """
        What multipass answers a command with, and what the command changes.

        :param args: the command and its arguments.
        :return: the exit code, standard output and standard error.
        """
        word = args[0]
        if word in self.failures:
            code, message = self.failures[word]
            return code, "", message
        if word in self.handlers:
            return self.handlers[word](args)
        if word == "list":
            listing = [
                {"name": name, "state": state, "ipv4": [], "release": "24.04 LTS"}
                for name, state in self.instances.items()
            ]
            return 0, self.list_stdout if self.list_stdout is not None else json.dumps({"list": listing}), ""
        if word == "stop":
            name = args[-1]
            if "--force" not in args and (self.instances.get(name) != "Running" or self.refuse_graceful_stop):
                return 2, "", f"stop failed: {name} didn't stop"
            self.instances[name] = "Stopped"
        if word == "delete":
            self.instances.pop(args[-1], None)
        if word == "exec":
            return 0, self.exec_stdout, ""
        return 0, "", ""


@pytest.fixture(name="cli")
def fixture_cli(monkeypatch) -> FakeMultipassCLI:
    """
    A FakeMultipassCLI that runnerd's subprocess.run calls go to, for the test's duration.

    :return: the stand-in, for the test to set up and inspect.
    """
    fake = FakeMultipassCLI()
    monkeypatch.setattr(runnerd.subprocess, "run", fake.run)
    return fake
