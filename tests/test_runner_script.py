"""
Tests for the runner script, RUNNER_SCRIPT, run as a slot runs it: with bash, /bin/bash and pgrep.

POSIX only: on Windows these are skipped. The script runs in the slots, never on a Windows host.
"""

import os
import subprocess
import sys
from typing import Iterator, Optional

import pytest

from runnerd import RUNNER_SCRIPT

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs the slot's bash script, with /bin/bash and pgrep")


def run_script(tmp_path, *args: str, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """
    Runs RUNNER_SCRIPT with the runner user's home in tmp_path.

    :param args: the mode and its arguments.
    :param env: the script's environment; this process's when None.
    :return: the finished script.
    """
    script = tmp_path / "runner.sh"
    script.write_text(RUNNER_SCRIPT.replace("/home/runner", str(tmp_path)), encoding="utf-8")
    return subprocess.run(
        ["bash", str(script), *args], capture_output=True, text=True, check=False, timeout=10, env=env
    )


@pytest.fixture(name="stand_in_runner")
def fixture_stand_in_runner(tmp_path) -> Iterator[subprocess.Popen]:
    """
    A process running tmp_path/actions-runner/run.sh as the script's run mode starts the runner, until the test ends.

    :return: the process.
    """
    (tmp_path / "actions-runner").mkdir()
    run_sh = tmp_path / "actions-runner" / "run.sh"
    run_sh.write_text("sleep 30\n", encoding="utf-8")
    process = subprocess.Popen(["/bin/bash", str(run_sh), "--jitconfig", "x"])  # pylint: disable=consider-using-with
    yield process
    process.kill()
    process.wait()


def test_script_is_valid_bash():
    """The script parses."""
    subprocess.run(["bash", "-n"], input=RUNNER_SCRIPT, text=True, check=True)


def test_script_alive_without_a_runner(tmp_path):
    """With no run.sh running, alive answers gone, and follow ends at once."""
    assert run_script(tmp_path, "alive").stdout == "gone\n"
    follow = run_script(tmp_path, "follow")
    assert (follow.returncode, follow.stdout) == (0, "")


def test_script_alive_needs_no_record(tmp_path, stand_in_runner):
    """
    alive finds the runner by its command line, so there is no record of it to lose: a runner that runs is alive,
    and gone once it has exited.
    """
    assert not list(tmp_path.glob("*.pid"))
    assert run_script(tmp_path, "alive").stdout == "alive\n"
    stand_in_runner.kill()
    stand_in_runner.wait()
    assert run_script(tmp_path, "alive").stdout == "gone\n"


@pytest.mark.parametrize(
    "decoy",
    [
        ["tail", "-f", "{run_sh}"],
        ["/bin/bash", "{run_sh}", "--version"],
        ["bash", "{run_sh}", "--jitconfig", "x"],
        ["/bin/sh", "-c", "sleep 30", "/bin/bash", "{run_sh}", "--jitconfig", "x"],
    ],
)
def test_script_alive_ignores_other_processes_that_name_run_sh(tmp_path, stand_in_runner, decoy):
    """
    Only the runner's own invocation counts: a process that names run.sh and outlives the runner (tail -f run.sh, a
    run.sh without a JIT configuration, or one whose command line holds the invocation further along) doesn't keep
    the runner alive, nor follow waiting.
    """
    run_sh = str(tmp_path / "actions-runner" / "run.sh")
    with subprocess.Popen([part.format(run_sh=run_sh) for part in decoy]) as other:
        try:
            assert run_script(tmp_path, "alive").stdout == "alive\n"
            stand_in_runner.kill()
            stand_in_runner.wait()
            assert other.poll() is None
            assert run_script(tmp_path, "alive").stdout == "gone\n"
            follow = run_script(tmp_path, "follow")
            assert (follow.returncode, follow.stdout) == (0, "")
        finally:
            other.kill()


def test_script_alive_when_pgrep_fails(tmp_path, stand_in_runner):
    """When pgrep itself fails, alive answers neither alive nor gone, and exits non-zero."""
    assert stand_in_runner.poll() is None
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "pgrep").write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    (fake_bin / "pgrep").chmod(0o755)
    result = run_script(tmp_path, "alive", env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"})
    assert (result.returncode, result.stdout) == (1, "")
    assert "pgrep exited 3" in result.stderr


def test_script_refuses_an_unknown_mode(tmp_path):
    """A mode the script doesn't have is an error."""
    result = run_script(tmp_path, "restart")
    assert result.returncode == 2
    assert "usage" in result.stderr
