"""Tests for the errors runnerd retries (MultipassError, GitHubError) and for what happens to the rest."""

import io
import logging
import subprocess
import sys
import threading
import urllib.error

import pytest

import runnerd
from runnerd import Config, GitHub, GitHubError, Multipass, MultipassError, UncaughtErrors, build


@pytest.fixture(name="make_config")
def fixture_make_config(config_path):
    """
    :return: a function that makes a Config from config_path's settings and its keyword arguments.
    """
    return lambda **settings: Config(config_path(**settings))


@pytest.mark.parametrize("command", [["false"], ["/nonexistent/token-command"]])
def test_token_command_failure_is_github_error(make_config, command):
    """A token command that fails or doesn't exist is a GitHubError, which the slot retries."""
    with pytest.raises(GitHubError, match="could not read the GitHub token"):
        make_config(token_command=command, token_file=None).token()


def test_missing_token_file_is_github_error(make_config, tmp_path):
    """A token file that can't be read is a GitHubError."""
    with pytest.raises(GitHubError, match="could not read the GitHub token"):
        make_config(token_file=str(tmp_path / "absent")).token()


def test_empty_token_is_github_error(make_config):
    """An empty token is a GitHubError, not a request GitHub rejects."""
    with pytest.raises(GitHubError, match="empty"):
        make_config(token_command=["printf", "  \\n"], token_file=None).token()


class FakeResponse(io.BytesIO):
    """What urlopen returns: a readable body with a status."""

    status = 200


def test_busy_reads_the_runner(make_config, monkeypatch):
    """busy() is the runner's busy flag."""
    monkeypatch.setattr(runnerd.urllib.request, "urlopen", lambda request, timeout: FakeResponse(b'{"busy": true}'))
    assert GitHub(make_config()).busy(7) is True


def test_busy_is_none_for_a_runner_github_removed(make_config, monkeypatch):
    """A 404 (the runner is gone, or the token can't see it) makes busy() None: neither busy nor idle."""

    def not_found(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(runnerd.urllib.request, "urlopen", not_found)
    assert GitHub(make_config()).busy(7) is None


@pytest.mark.parametrize("found", [True, False])
def test_delete_says_whether_github_deleted_the_runner(make_config, monkeypatch, found):
    """delete() is True when GitHub deleted the runner (204), and False for a 404, which isn't a confirmed delete."""

    def answer(request, **_kwargs):
        if not found:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        response = FakeResponse(b"")
        response.status = 204
        return response

    monkeypatch.setattr(runnerd.urllib.request, "urlopen", answer)
    assert GitHub(make_config()).delete(7) is found


@pytest.mark.parametrize(
    "failure, message",
    [
        (urllib.error.URLError("no route to host"), "no route to host"),
        (TimeoutError("timed out"), "timed out"),
        (ConnectionResetError("reset by peer"), "reset by peer"),
    ],
)
def test_network_failure_is_github_error(make_config, monkeypatch, failure, message):
    """No network, a timeout or a dropped connection is a GitHubError, which the slot retries."""

    def fail(request, timeout):
        raise failure

    monkeypatch.setattr(runnerd.urllib.request, "urlopen", fail)
    with pytest.raises(GitHubError, match=message):
        GitHub(make_config()).busy(7)


def test_server_error_is_github_error(make_config, monkeypatch):
    """An HTTP error other than 404 is a GitHubError with GitHub's answer in it."""

    def busy_runner(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 422, "Unprocessable", {}, io.BytesIO(b"runner is busy"))

    monkeypatch.setattr(runnerd.urllib.request, "urlopen", busy_runner)
    with pytest.raises(GitHubError, match="422 runner is busy"):
        GitHub(make_config()).delete(7)


def test_body_that_is_not_json_is_github_error(make_config, monkeypatch):
    """A 200 whose body isn't JSON is a GitHubError, not a crash."""
    monkeypatch.setattr(runnerd.urllib.request, "urlopen", lambda request, timeout: FakeResponse(b"<html>"))
    with pytest.raises(GitHubError):
        GitHub(make_config()).busy(7)


def test_multipass_that_exits_non_zero_is_multipass_error():
    """A multipass command that fails is a MultipassError (with check, the default)."""
    with pytest.raises(MultipassError, match="exited 1"):
        Multipass(sys.executable).run("-c", "raise SystemExit(1)")


def test_multipass_that_is_missing_is_multipass_error():
    """A multipass path that doesn't exist is a MultipassError, not an OSError that ends the slot's thread."""
    with pytest.raises(MultipassError, match="could not run"):
        Multipass("/nonexistent/multipass").run("list")


def test_multipass_that_hangs_is_multipass_error():
    """A multipass command that outlives its timeout is killed, and is a MultipassError."""
    with pytest.raises(MultipassError, match="took over"):
        Multipass(sys.executable).run("-c", "import time; time.sleep(5)", timeout=0.2)


def test_recovery_without_powershell_is_logged(caplog, monkeypatch):
    """A recovery whose PowerShell can't run, or hangs, is logged; it doesn't end the slot's thread."""

    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=300)

    monkeypatch.setattr(runnerd.subprocess, "run", hang)
    with caplog.at_level(logging.ERROR, logger="runnerd"):
        Multipass("multipass", recover_slots=["windows-1"]).recover()
    assert "restarting multipassd failed" in caplog.text


class FakeBuildMultipass:
    """The Multipass methods build() calls; launch() fails as told, by slot name."""

    def __init__(self, launch_failures: dict):
        self.launch_failures = launch_failures

    def state(self, _name, _timeout=None):
        """No slot exists yet."""
        return None

    def launch(self, name, _config, _budget=None):
        """Raises the exception launch_failures gives the slot, if any."""
        if name in self.launch_failures:
            raise self.launch_failures[name]

    def stop(self, _name):
        """Nothing to stop (Mac and Windows)."""

    def run(self, *_args, **_kwargs):
        """Nothing to run: a bounded build (Linux) stops a slot with multipass stop itself."""

    def snapshot(self, _name, **_timeouts):
        """Nothing to snapshot."""


def test_build_succeeds(make_config):
    """build() returns 0 when every slot builds."""
    assert build(make_config(), FakeBuildMultipass({}), force=False) == 0


def test_build_fails_when_a_slot_fails(make_config):
    """A slot whose launch fails makes build() return 1."""
    failures = {"mac-2": MultipassError("cloud-init failed")}
    assert build(make_config(), FakeBuildMultipass(failures), force=False) == 1


def test_build_fails_when_a_slot_crashes(make_config, monkeypatch):
    """A slot whose thread ends on an unexpected error counts as failed: build() doesn't return 0."""
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    failures = {"mac-1": KeyError("state")}
    assert build(make_config(), FakeBuildMultipass(failures), force=False) == 1


def test_uncaught_thread_exception_is_logged(caplog):
    """An exception that ends a thread goes to the log, with its traceback."""

    def fail():
        raise KeyError("busy")

    thread = threading.Thread(target=fail, name="mac-1")
    with caplog.at_level(logging.CRITICAL, logger="runnerd"):
        previous, threading.excepthook = threading.excepthook, UncaughtErrors.log_in_thread
        try:
            thread.start()
            thread.join()
        finally:
            threading.excepthook = previous
    assert "mac-1 failed" in caplog.text
    assert "KeyError: 'busy'" in caplog.text
