"""
Tests for how runnerd reads the GitHub token from token_command (Config.token), as a Linux host runs the runner App's
ih-github runner-app-token: the token on success; on a failure or a timeout, an error that names the exit code and
carries the command's standard error, cut short, and never its standard output, which may hold the token.

The stand-in commands are this Python, run with -c: they work on every host.
"""

import logging
import sys
import threading
import time
import traceback
from typing import Callable, List

import pytest
from conftest import FakeMultipassCLI

import runnerd
from runnerd import TOKEN_STDERR_CHARACTERS, Config, GitHub, GitHubError, Multipass, Slot

# Shaped as GitHub's installation tokens are, ghs_ and 36 characters; made up, and put together here so that nothing
# that looks for tokens in the repository's text finds one.
TOKEN = "ghs_" + "0123456789" * 3 + "abcdef"


class StandIn:
    """A stand-in token command, and what an error about it can show."""

    @staticmethod
    def command(code: str) -> List[str]:
        """
        :param code: what the stand-in does, in Python.
        :return: token_command for it.
        """
        return [sys.executable, "-c", f"import sys, time\n{code}"]

    @staticmethod
    def everything_said(error: BaseException) -> str:
        """
        :param error: an exception.
        :return: all the text it can give: its message, its repr, and its traceback with whatever it was raised
            from.
        """
        return "\n".join([str(error), repr(error), "".join(traceback.format_exception(type(error), error, None))])


@pytest.fixture(name="token_config")
def fixture_token_config(config_path: Callable[..., str]) -> Callable[[str], Config]:
    """
    :return: a function that makes a Config whose token_command runs the given Python.
    """
    return lambda code: Config(config_path(token_command=StandIn.command(code), token_file=None))


def test_the_token_on_success(token_config: Callable[[str], Config]) -> None:
    """The command's standard output, stripped, is the token."""
    assert token_config(f"print({TOKEN!r})").token() == TOKEN


def test_a_failing_command_names_its_exit_code_and_carries_its_standard_error(
    token_config: Callable[[str], Config],
) -> None:
    """
    A command that prints a token and fails: the error has its exit code and its standard error; the token, on its
    standard output, is in neither the error nor anything the error was raised from.
    """
    config = token_config(
        f"print({TOKEN!r}); sys.stdout.flush(); "
        "print('Error: KMS refused to sign: AccessDeniedException', file=sys.stderr); sys.exit(1)"
    )
    with pytest.raises(GitHubError) as raised:
        config.token()
    message = str(raised.value)
    assert message.startswith("could not read the GitHub token: the token command (")
    assert "exited 1: Error: KMS refused to sign: AccessDeniedException" in message
    assert TOKEN not in StandIn.everything_said(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_wrong_input_exits_2(token_config: Callable[[str], Config]) -> None:
    """ih-github exits 2 for a wrong input: the error says so, with its line."""
    config = token_config("print('Error: Invalid value for --kms-key-arn', file=sys.stderr); sys.exit(2)")
    with pytest.raises(GitHubError, match="exited 2: Error: Invalid value for --kms-key-arn"):
        config.token()


def test_a_failing_command_with_nothing_to_say(token_config: Callable[[str], Config]) -> None:
    """A command that fails with nothing on its standard error: the error says that."""
    with pytest.raises(GitHubError, match="exited 3, with nothing on its standard error"):
        token_config(f"print({TOKEN!r}); sys.exit(3)").token()


def test_its_standard_error_is_cut_short(token_config: Callable[[str], Config]) -> None:
    """A command that says a lot: the error carries the end of it, no more than TOKEN_STDERR_CHARACTERS of it."""
    config = token_config("print('x' * 10000 + ' the end', file=sys.stderr); sys.exit(1)")
    with pytest.raises(GitHubError) as raised:
        config.token()
    said = str(raised.value).split("exited 1: ", 1)[1]
    assert said.endswith(" the end") and said.startswith("...")
    assert len(said) <= TOKEN_STDERR_CHARACTERS + 3


def test_a_command_that_runs_out_of_time_is_killed(
    token_config: Callable[[str], Config], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A command that hangs is killed once TOKEN_COMMAND_SECONDS run out. The error says so, with its exit code and what it
    said on its standard error until then, and holds nothing of what it printed on its standard output.
    """
    monkeypatch.setattr(runnerd, "TOKEN_COMMAND_SECONDS", 1)
    config = token_config(
        f"print({TOKEN!r}); sys.stdout.flush(); print('Error: waiting for KMS', file=sys.stderr); "
        "sys.stderr.flush(); time.sleep(60)"
    )
    started = time.monotonic()
    with pytest.raises(GitHubError) as raised:
        config.token()
    assert time.monotonic() - started < 20
    message = str(raised.value)
    assert "took over 1 s, and was killed (exit " in message
    assert message.endswith(": Error: waiting for KMS")
    assert TOKEN not in StandIn.everything_said(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_missing_command(config_path: Callable[..., str]) -> None:
    """A command that isn't there: the error names it."""
    config = Config(config_path(token_command=["/nonexistent/ih-github", "runner-app-token"], token_file=None))
    with pytest.raises(GitHubError, match=r"the token command \(/nonexistent/ih-github\) could not start: "):
        config.token()


def test_empty_output(token_config: Callable[[str], Config]) -> None:
    """A command that succeeds and prints nothing but whitespace: no token."""
    with pytest.raises(GitHubError, match="the GitHub token is empty"):
        token_config("print('  ')").token()


@pytest.mark.parametrize(
    "printed", [TOKEN + "\\nwarning: a newer version is out", TOKEN + " " + TOKEN, TOKEN + "\\x07"]
)
def test_output_that_isnt_one_token_is_refused_without_being_repeated(
    token_config: Callable[[str], Config], printed: str
) -> None:
    """
    A command whose output holds more than a token (a second line, a space, a control character) gives no token: such
    text in a request header would make an error that repeats it. The error doesn't repeat it either.
    """
    with pytest.raises(GitHubError, match="isn't a token") as raised:
        token_config(f"print('{printed}')").token()
    assert TOKEN not in StandIn.everything_said(raised.value)


@pytest.mark.parametrize(
    "token_command",
    ["/usr/local/bin/ih-github runner-app-token", [], [""], ["/usr/local/bin/ih-github", 2], {"command": "ih-github"}],
)
def test_token_command_is_checked_at_load(config_path: Callable[..., str], token_command: object) -> None:
    """token_command is a list of strings, the program first: anything else is refused when the config loads."""
    with pytest.raises(ValueError, match="token_command is a list of strings"):
        Config(config_path(token_command=token_command, token_file=None))


def test_the_token_reaches_no_log_when_the_command_fails(
    cli: FakeMultipassCLI, config_path: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    """
    A slot whose token command fails logs the failure, with its traceback, and tries again: no log record, at any
    level, holds the token the command printed.
    """
    cli.instances = {"mac-1": "Stopped"}
    config = Config(
        config_path(
            token_command=StandIn.command(
                f"print({TOKEN!r}); sys.stdout.flush(); print('Error: no installation', file=sys.stderr); sys.exit(1)"
            ),
            token_file=None,
        )
    )
    draining = threading.Event()

    class DrainOnRetry(logging.Handler):
        """Drains the slot once it has logged its first failure."""

        def emit(self, record: logging.LogRecord) -> None:
            """
            :param record: a record runnerd logged.
            """
            if "failed; retrying" in record.getMessage():
                draining.set()

    handler = DrainOnRetry()
    logger = logging.getLogger("runnerd")
    logger.addHandler(handler)
    try:
        with caplog.at_level(logging.DEBUG, logger="runnerd"):
            Slot("mac-1", config, Multipass("multipass"), GitHub(config), draining).run()
    finally:
        logger.removeHandler(handler)
    assert "the token command (" in caplog.text and "exited 1: Error: no installation" in caplog.text
    assert TOKEN not in caplog.text
    assert all(TOKEN not in (record.getMessage() + (record.exc_text or "")) for record in caplog.records)
