"""
Tests for the check at startup on Windows: a multipassd that doesn't answer is recovered once, before any slot's
first multipass command, instead of after one timeout per slot.
"""

import logging
import subprocess
import threading
from typing import Callable, List

import pytest
from conftest import FakeMultipassCLI

import runnerd
from runnerd import Config, LeftoverRunners, Multipass, Pool

SLOTS = ["windows-1", "windows-2"]


def answer_scripts(cli: FakeMultipassCLI, answers_after_restart: bool) -> Callable[[str], subprocess.CompletedProcess]:
    """
    Answers the recovery's PowerShell scripts: every VM turns off, and the service starts.

    :param cli: the FakeMultipassCLI.
    :param answers_after_restart: whether multipassd answers once its service has started again.
    :return: the function for cli.powershell.
    """

    def answer(script: str) -> subprocess.CompletedProcess:
        if "Start-Service" in script and answers_after_restart:
            cli.hanging.clear()
        return subprocess.CompletedProcess([], 0, "off\r\n" if "Stop-VM" in script else "", "")

    return answer


@pytest.fixture(autouse=True)
def short_recovery_wait(monkeypatch):
    """A recovery waits 50 ms for multipassd to answer after the restart, asking every 10 ms, not 300 s and 10 s."""
    monkeypatch.setattr(runnerd, "RECOVER_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(runnerd, "RECOVER_POLL_SECONDS", 0.01)


def test_multipassd_answers(cli):
    """When multipassd answers, the check is one multipass list, with its own timeout, and nothing else."""
    multipass = Multipass("multipass", recover_slots=SLOTS)
    multipass.recover_if_not_answering()
    assert cli.calls == [["list", "--format", "json"]]
    assert cli.options[0]["timeout"] == runnerd.STARTUP_CHECK_SECONDS
    assert not cli.scripts
    assert multipass.last_recovery is None


def test_multipassd_doesnt_answer(cli, caplog):
    """
    A list that times out brings one recovery, at once: multipassd is ended, the slots' VMs turned off, and the service
    started again, which then answers.
    """
    caplog.set_level(logging.INFO, logger="runnerd")
    cli.hanging.add("list")
    cli.powershell = answer_scripts(cli, answers_after_restart=True)
    multipass = Multipass("multipass", recover_slots=SLOTS)
    multipass.recover_if_not_answering()
    assert "multipass list took over 60 s at startup" in caplog.text
    assert "multipassd answers again" in caplog.text
    assert ["Stop-Process" in cli.scripts[0], "Start-Service" in cli.scripts[-1]] == [True, True]
    assert [script for script in cli.scripts if "Stop-VM" in script and "windows-1" in script]
    assert [script for script in cli.scripts if "Stop-VM" in script and "windows-2" in script]
    assert len(cli.commands("list")) == 2, "the check, and the recovery's wait for an answer"
    assert multipass.last_recovery is not None
    assert not multipass.recovering
    assert multipass.timeouts_in_a_row == 0


def test_multipassd_still_doesnt_answer_after_the_recovery(cli, caplog, monkeypatch):
    """
    A recovery that doesn't bring multipassd back is logged, and the check returns: the slots start, and their
    timeouts bring the next recovery, RECOVER_INTERVAL_SECONDS after this one, not at once.
    """
    cli.hanging.add("list")
    cli.powershell = answer_scripts(cli, answers_after_restart=False)
    multipass = Multipass("multipass", recover_slots=SLOTS)
    multipass.recover_if_not_answering()
    assert "multipassd still doesn't answer after the restart" in caplog.text
    assert len([script for script in cli.scripts if "Start-Service" in script]) == 1
    assert not multipass.recovering
    recoveries = []
    monkeypatch.setattr(multipass, "recover", lambda: recoveries.append("recover"))
    for _ in range(runnerd.RECOVER_AFTER_TIMEOUTS):
        multipass.timed_out()
    assert not recoveries, "the next recovery waits RECOVER_INTERVAL_SECONDS"
    monkeypatch.setattr(runnerd, "RECOVER_INTERVAL_SECONDS", 0)
    for _ in range(runnerd.RECOVER_AFTER_TIMEOUTS):
        multipass.timed_out()
    assert recoveries == ["recover"]


def test_multipass_list_that_fails_is_an_answer(cli, caplog):
    """A list that fails, rather than hangs, is multipassd answering: logged, and no recovery."""
    cli.failures["list"] = (2, "list failed: cannot connect to the multipass socket")
    Multipass("multipass", recover_slots=SLOTS).recover_if_not_answering()
    assert "multipass list exited 2 at startup: list failed: cannot connect" in caplog.text
    assert not cli.scripts


def test_multipass_that_cant_run(caplog, monkeypatch):
    """A multipass that can't run is logged, and isn't recovered: the slots retry as they would without the check."""

    def missing(argv: List[str], **_kwargs) -> subprocess.CompletedProcess:
        if argv[0] == runnerd.POWERSHELL:
            raise AssertionError("no recovery")
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr(runnerd.subprocess, "run", missing)
    Multipass("/nonexistent/multipass", recover_slots=SLOTS).recover_if_not_answering()
    assert "could not run /nonexistent/multipass at startup" in caplog.text


@pytest.fixture(name="serve")
def fixture_serve(cli, monkeypatch) -> dict:
    """
    run() without its slots or GitHub: Pool.serve() records the multipass commands and scripts run before it, when
    the slots would start, and the leftovers aren't looked for.

    :return: a dict that gets what ran before Pool.serve(), as calls and scripts.
    """
    seen: dict = {}

    def serve(_pool: Pool) -> int:
        seen.update(calls=list(cli.calls), scripts=list(cli.scripts))
        return 0

    monkeypatch.setattr(Pool, "serve", serve)
    monkeypatch.setattr(LeftoverRunners, "watch", lambda _leftovers, _draining: None)
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda *args, **kwargs: None)
    return seen


@pytest.mark.parametrize("answers", [True, False])
def test_run_on_windows_checks_before_the_slots_start(cli, config_path, monkeypatch, serve, answers):
    """
    On Windows, run() checks multipassd before any slot starts, and recovers it then if it doesn't answer: by the time
    the slots would make their first multipass command, the check and the recovery are done.
    """
    monkeypatch.setattr(runnerd.sys, "platform", "win32")
    if not answers:
        cli.hanging.add("list")
    cli.powershell = answer_scripts(cli, answers_after_restart=True)
    config = Config(config_path(host="windows"))
    assert runnerd.run(config, Multipass("multipass")) == 0
    assert serve["calls"][0] == ["list", "--format", "json"]
    assert len(serve["calls"]) == (1 if answers else 2)
    assert any("Start-Service" in script for script in serve["scripts"]) is not answers


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_run_elsewhere_doesnt_check(cli, config_path, monkeypatch, serve, platform):
    """Elsewhere there is no recovery, and run() makes no multipass command before the slots start, as before."""
    monkeypatch.setattr(runnerd.sys, "platform", platform)
    assert runnerd.run(Config(config_path()), Multipass("multipass")) == 0
    assert not serve["calls"]
    assert not cli.scripts


def test_run_looks_for_leftovers_in_a_thread(config_path, monkeypatch, serve):
    """run() looks for the leftover runners in a thread of its own, so that GitHub can't hold up the slots' start."""
    monkeypatch.setattr(runnerd.sys, "platform", "linux")
    threads = []
    watched = threading.Event()

    def watch(_leftovers: LeftoverRunners, _draining: threading.Event) -> None:
        threads.append(threading.current_thread().name)
        watched.set()

    monkeypatch.setattr(LeftoverRunners, "watch", watch)
    assert runnerd.run(Config(config_path()), Multipass("multipass")) == 0
    assert watched.wait(5)
    assert serve["calls"] == []
    assert threads == ["leftovers"]
