"""
Tests for how runnerd reads the GitHub token from token_command (Config.token), as a Linux host runs the runner App's
ih-github runner-app-token: the token on success; on a failure or a timeout, an error that names the exit code and
carries the command's standard error, cut short, and never its standard output, which may hold the token.

The stand-in commands are this Python, run with -c: they work on every host.
"""

import io
import logging
import pathlib
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from typing import Callable, List, Tuple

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
    "printed",
    [TOKEN + "\\nwarning: a newer version is out", TOKEN + " " + TOKEN, TOKEN + "\\x07"],
    ids=["second line", "space", "control character"],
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


# A token of the newer, longer kind: GitHub's installation tokens have no fixed length.
LONG_TOKEN = "ghs_" + "abcdefghij" * 20
# An App's JWT, as an echo of the request might show it.
JWT = "eyJhbGciOiJSUzI1NiJ9" + "." + "eyJpc3MiOiIxIn0" + "." + "c2lnbmF0dXJl"


@pytest.mark.parametrize(
    "said",
    [
        # The command echoes what it printed on its standard output, the token.
        f"Error: GitHub answered for {TOKEN}",
        # A token of GitHub's forms that the command never printed, a long one among them, and a JWT.
        f"Error: refused {LONG_TOKEN} and {JWT}",
        f"Error: request had Authorization: Bearer {TOKEN}xyz",
    ],
    ids=["echo", "forms", "bearer"],
)
def test_a_failing_command_that_echoes_a_credential_doesnt_pass_it_on(
    token_config: Callable[[str], Config], said: str
) -> None:
    """
    A failing command whose standard error holds the token it printed, or anything of a GitHub credential's form: the
    error keeps the exit code and the rest of the line, and none of the credential, not even part of it.
    """
    config = token_config(f"print({TOKEN!r}); sys.stdout.flush(); print({said!r}, file=sys.stderr); sys.exit(1)")
    with pytest.raises(GitHubError) as raised:
        config.token()
    message = str(raised.value)
    assert "exited 1: Error: " in message and "[REDACTED]" in message
    for credential in (TOKEN, LONG_TOKEN, JWT, TOKEN[-12:], LONG_TOKEN[-12:]):
        assert credential not in StandIn.everything_said(raised.value)


def test_a_credential_at_the_cut_is_scrubbed_first(token_config: Callable[[str], Config]) -> None:
    """A credential where the standard error is cut short is scrubbed before the cut: no part of it is left."""
    config = token_config(f"print({TOKEN!r} + 'y' * 490, file=sys.stderr); sys.exit(1)")
    with pytest.raises(GitHubError) as raised:
        config.token()
    assert TOKEN[-10:] not in StandIn.everything_said(raised.value)


def test_a_command_that_runs_out_of_time_and_echoes_the_token(
    token_config: Callable[[str], Config], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command that echoes the token on its standard error and then hangs: the timeout's error doesn't hold it."""
    monkeypatch.setattr(runnerd, "TOKEN_COMMAND_SECONDS", 1)
    config = token_config(
        f"print({TOKEN!r}); sys.stdout.flush(); print('Error: no answer for ' + {TOKEN!r}, file=sys.stderr); "
        "sys.stderr.flush(); time.sleep(60)"
    )
    with pytest.raises(GitHubError, match="took over 1 s") as raised:
        config.token()
    assert "Error: no answer for [REDACTED]" in str(raised.value)
    assert TOKEN not in StandIn.everything_said(raised.value)


# What a stand-in token command runs to start a child that inherits its standard output and error, and outlives the
# test's time limits.
CHILD = "import subprocess; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'])"


def test_a_child_that_holds_the_pipes_doesnt_hold_up_the_timeout(
    token_config: Callable[[str], Config], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A command that says something on its standard error, starts a child that inherits both of its pipes and outlives
    both time limits, and hangs: runnerd kills it and gives up on its pipes within TOKEN_COMMAND_SECONDS and
    TOKEN_KILL_SECONDS, and still says what it had said, without the token it printed.
    """
    monkeypatch.setattr(runnerd, "TOKEN_COMMAND_SECONDS", 1)
    monkeypatch.setattr(runnerd, "TOKEN_KILL_SECONDS", 1)
    config = token_config(
        f"print({TOKEN!r}); print('Error: waiting for KMS', file=sys.stderr); sys.stdout.flush(); sys.stderr.flush(); "
        f"{CHILD}; time.sleep(60)"
    )
    started = time.monotonic()
    with pytest.raises(GitHubError) as raised:
        config.token()
    assert time.monotonic() - started < 4
    assert "took over 1 s, and was killed (exit " in str(raised.value)
    assert str(raised.value).endswith(": Error: waiting for KMS")
    assert TOKEN not in StandIn.everything_said(raised.value)


def test_a_command_that_exits_while_a_child_holds_its_output_gives_no_token(
    token_config: Callable[[str], Config], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A command that prints a token and exits 0 while a child it started still holds its standard output: runnerd can't
    know the output is whole, gives up on it after TOKEN_KILL_SECONDS, and fails, without the token.
    """
    monkeypatch.setattr(runnerd, "TOKEN_KILL_SECONDS", 1)
    config = token_config(f"print({TOKEN!r}); sys.stdout.flush(); {CHILD}; sys.exit(0)")
    started = time.monotonic()
    with pytest.raises(GitHubError, match="exited 0, but a process it started still holds its output open") as raised:
        config.token()
    assert time.monotonic() - started < 4
    assert TOKEN not in StandIn.everything_said(raised.value)


def test_a_token_file_that_isnt_utf_8_is_a_clean_error(config_path: Callable[..., str], tmp_path: pathlib.Path) -> None:
    """A token file with a byte that isn't UTF-8 after the token: a GitHubError that holds nothing of the file."""
    token_file = tmp_path / "token-bytes"
    token_file.write_bytes(TOKEN.encode() + b"\xff\n")
    with pytest.raises(GitHubError, match="isn't UTF-8 text") as raised:
        Config(config_path(token_file=str(token_file))).token()
    assert TOKEN not in StandIn.everything_said(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


class Reflecting:  # pylint: disable=too-few-public-methods
    """urlopen, as a GitHub, or a proxy in front of it, that reflects the request's Authorization in its error."""

    def __init__(self, kind: str) -> None:
        """
        :param kind: http, for an HTTP error whose reason and body hold the Authorization; transport, for a
            connection error whose reason does.
        """
        self.kind = kind

    def urlopen(self, request: urllib.request.Request, **_options: object) -> io.BytesIO:
        """
        :param request: the request runnerd sends.
        :raises urllib.error.HTTPError: a 401 that reflects the Authorization, for http.
        :raises urllib.error.URLError: a refusal that reflects it, for transport.
        """
        authorization = request.get_header("Authorization")
        if self.kind == "http":
            body = io.BytesIO(f'{{"message": "Bad credentials", "sent": "{authorization}"}}'.encode())
            raise urllib.error.HTTPError(request.full_url, 401, f"Unauthorized {authorization}", {}, body)
        raise urllib.error.URLError(f"proxy refused {authorization}")


@pytest.mark.parametrize("kind, kept", [("http", "401 "), ("transport", "<urlopen error proxy refused ")])
def test_a_github_error_that_reflects_the_token_doesnt_pass_it_on(
    config_path: Callable[..., str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    kept: str,
) -> None:
    """
    GitHub's answer, or a connection error, that reflects the Authorization header: the GitHubError keeps the status or
    the cause, and holds no token, nor does anything it was raised from, nor the logged traceback.
    """
    token_file = tmp_path / "token-file"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    monkeypatch.setattr(runnerd.urllib.request, "urlopen", Reflecting(kind).urlopen)
    with caplog.at_level(logging.DEBUG, logger="runnerd"):
        with pytest.raises(GitHubError) as raised:
            GitHub(Config(config_path(token_file=str(token_file)))).busy(7)
        logging.getLogger("runnerd").error("[mac-1] failed", exc_info=raised.value)
    assert f"GitHub GET /orgs/example/actions/runners/7: {kept}" in str(raised.value)
    assert TOKEN not in StandIn.everything_said(raised.value)
    assert TOKEN not in caplog.text
    assert raised.value.__cause__ is None and raised.value.__context__ is None


# A stateless installation token, as GitHub documents them: ghs_<id>_<header>.<payload>.<signature>. Made up.
STATELESS = (
    "ghs_" + "1234567" + "_" + "eyJhbGciOiJSUzI1NiJ9" + "." + "eyJpc3MiOiIxIiwic3ViIjoiMiJ9" + "." + "c2lnbmF0dXJl-_x"
)
PAT = "github_pat_" + "11ABCDEFG0" * 3 + "_" + "abcdefghij" * 5


@pytest.mark.parametrize(
    "credential",
    [STATELESS, TOKEN, LONG_TOKEN, PAT, "v1." + "0123456789abcdef" * 2 + "01234567"],
    ids=["stateless", "classic", "long", "pat", "v1"],
)
@pytest.mark.parametrize("before", ["Error: refused ", "Error: refused error_token_", "x"], ids=["space", "word", "x"])
def test_a_credential_on_stderr_is_scrubbed_whole_with_nothing_on_stdout(
    token_config: Callable[[str], Config], caplog: pytest.LogCaptureFixture, credential: str, before: str
) -> None:
    """
    A failing command that prints nothing on its standard output, and a credential on its standard error, whatever is
    right before it: the whole credential is scrubbed, its last part too (a stateless token's signature, say), from
    the error, what it was raised from, and the log.
    """
    config = token_config(f"print({before + credential + ' at the end'!r}, file=sys.stderr); sys.exit(1)")
    with caplog.at_level(logging.DEBUG, logger="runnerd"):
        with pytest.raises(GitHubError) as raised:
            config.token()
        logging.getLogger("runnerd").error("[mac-1] failed", exc_info=raised.value)
    said = StandIn.everything_said(raised.value) + caplog.text
    assert "exited 1: " in str(raised.value) and "[REDACTED] at the end" in str(raised.value)
    for part in (credential, credential[-10:], credential.split(".")[-1]):
        assert part not in said
