"""
Tests for the check of the slots' firewall rules: on Linux, `run` starts no slot unless both nftables tables, their
chains and the chains' drops are loaded, and exits 1 saying what is missing. Mac and Windows don't check.

nft is the FakeMultipassCLI's: it prints cli.ruleset, which starts as what nft printed on a host with the rules loaded.
"""

import logging
import subprocess
import sys
import threading
from typing import Callable, List, Tuple

import pytest
from conftest import nft_ruleset

import runnerd
from runnerd import LeftoverRunners, Pool, SlotRules, SlotRulesError

LIST_RULESET = [runnerd.NFT, "--json", "list", "ruleset"]


def kind_of(item: dict) -> str:
    """
    :param item: an object of nft's listing: {"chain": {...}}, say.
    :return: its kind: metainfo, table, set, chain or rule.
    """
    return next(iter(item))


def without_table(ruleset: dict, family: str) -> None:
    """
    Takes a table out of the listing, with everything in it, as `nft delete table` does.

    :param ruleset: nft's listing.
    :param family: the table's family: inet or bridge.
    """
    ruleset["nftables"] = [item for item in ruleset["nftables"] if item[kind_of(item)].get("family") != family]


def without_rules(ruleset: dict, family: str, chain: str, keep: int = 0) -> None:
    """
    Takes a chain's rules out of the listing, as `nft flush chain` does, or all but its first few.

    :param ruleset: nft's listing.
    :param family: the family of the chain's table.
    :param chain: the chain.
    :param keep: how many of its rules stay, from the first.
    """
    kept: List[dict] = []
    seen = 0
    for item in ruleset["nftables"]:
        rule = item.get("rule")
        if rule and (rule["family"], rule["chain"]) == (family, chain):
            seen += 1
            if seen > keep:
                continue
        kept.append(item)
    ruleset["nftables"] = kept


def without_chain(ruleset: dict, family: str, chain: str) -> None:
    """
    Takes a chain out of the listing, with its rules, as `nft delete chain` does.

    :param ruleset: nft's listing.
    :param family: the family of the chain's table.
    :param chain: the chain.
    """
    without_rules(ruleset, family, chain)
    ruleset["nftables"] = [
        item
        for item in ruleset["nftables"]
        if not ("chain" in item and (item["chain"]["family"], item["chain"]["name"]) == (family, chain))
    ]


def rehook(ruleset: dict, family: str, chain: str, hook: str) -> None:
    """
    Puts a chain on another hook; with no hook, makes it a regular chain, which no packet reaches on its own.

    :param ruleset: nft's listing.
    :param family: the family of the chain's table.
    :param chain: the chain.
    :param hook: the hook, or "" for none.
    """
    for item in ruleset["nftables"]:
        listed = item.get("chain")
        if listed and (listed["family"], listed["name"]) == (family, chain):
            if hook:
                listed["hook"] = hook
            else:
                for key in ("type", "hook", "prio", "policy"):
                    del listed[key]


# What can be missing of the rules, each with the change to nft's listing that makes it so, and what the log must say.
MISSING = [
    pytest.param(lambda rules: without_table(rules, "inet"), ["no table inet runnerd_slots"], id="no-inet-table"),
    pytest.param(lambda rules: without_table(rules, "bridge"), ["no table bridge runnerd_slots"], id="no-bridge-table"),
    pytest.param(
        lambda rules: (without_table(rules, "inet"), without_table(rules, "bridge")),
        ["no table inet runnerd_slots", "no table bridge runnerd_slots"],
        id="no-table",
    ),
    pytest.param(
        lambda rules: without_chain(rules, "inet", "forward"),
        ["no chain forward in table inet runnerd_slots"],
        id="no-inet-forward-chain",
    ),
    pytest.param(
        lambda rules: without_chain(rules, "inet", "input"),
        ["no chain input in table inet runnerd_slots"],
        id="no-inet-input-chain",
    ),
    pytest.param(
        lambda rules: without_chain(rules, "bridge", "forward"),
        ["no chain forward in table bridge runnerd_slots"],
        id="no-bridge-forward-chain",
    ),
    pytest.param(
        lambda rules: rehook(rules, "inet", "input", ""),
        ["chain input in table inet runnerd_slots isn't on the input hook"],
        id="inet-input-chain-on-no-hook",
    ),
    pytest.param(
        lambda rules: rehook(rules, "bridge", "forward", "input"),
        ["chain forward in table bridge runnerd_slots isn't on the forward hook"],
        id="bridge-forward-chain-on-another-hook",
    ),
    pytest.param(
        lambda rules: without_rules(rules, "inet", "forward"),
        ["chain forward in table inet runnerd_slots has 0 of its 2 rules that drop"],
        id="inet-forward-chain-flushed",
    ),
    pytest.param(
        lambda rules: without_rules(rules, "inet", "forward", keep=1),
        ["chain forward in table inet runnerd_slots has 1 of its 2 rules that drop"],
        id="inet-forward-chain-without-its-ipv6-drop",
    ),
    pytest.param(
        lambda rules: without_rules(rules, "inet", "input", keep=3),
        ["chain input in table inet runnerd_slots has 0 of its 1 rules that drop"],
        id="inet-input-chain-without-its-drop",
    ),
    pytest.param(
        lambda rules: without_rules(rules, "bridge", "forward"),
        ["chain forward in table bridge runnerd_slots has 0 of its 1 rules that drop"],
        id="bridge-forward-chain-flushed",
    ),
    pytest.param(
        lambda rules: rules.update(nftables=rules["nftables"][:1]),
        ["no table inet runnerd_slots", "no table bridge runnerd_slots"],
        id="empty-ruleset",
    ),
]


def nft_missing(_args: List[str]) -> Tuple[int, str, str]:
    """nft isn't installed."""
    raise FileNotFoundError(2, "No such file or directory", runnerd.NFT)


# How nft can fail to say, each as the fake's answer for nft, and what the log must say.
NO_ANSWER = [
    pytest.param(nft_missing, f"could not run {runnerd.NFT}", id="nft-missing"),
    pytest.param(
        lambda _args: (1, "", "Operation not permitted (you must be root)\n"),
        "nft --json list ruleset exited 1: Operation not permitted (you must be root)",
        id="nft-fails",
    ),
    pytest.param(lambda _args: (0, "", ""), "printed something unexpected", id="nft-prints-nothing"),
    pytest.param(
        lambda _args: (0, "table inet runnerd_slots {\n}\n", ""), "printed something unexpected", id="nft-prints-text"
    ),
    pytest.param(lambda _args: (0, "{}", ""), "printed something unexpected", id="json-without-nftables"),
    pytest.param(lambda _args: (0, "[]", ""), "printed something unexpected", id="json-list"),
    pytest.param(lambda _args: (0, '{"nftables": {}}', ""), "printed something unexpected", id="nftables-not-a-list"),
    pytest.param(
        lambda _args: (0, '{"nftables": ["table"]}', ""), "printed something unexpected", id="nftables-of-strings"
    ),
]


@pytest.fixture(name="started")
def fixture_started(monkeypatch) -> List[str]:
    """
    `run` without its slots or GitHub: Pool.serve(), which starts the slots, and the leftover runners' removal, which
    asks GitHub, only record that they were reached.

    :return: what was reached, in order: "leftovers", "slots".
    """
    reached: List[str] = []
    listed = threading.Event()

    def serve(_pool: Pool) -> int:
        # The leftovers' thread starts before the slots do: wait for it, so that the order recorded is run()'s.
        listed.wait(5)
        reached.append("slots")
        return 0

    def watch(_leftovers: LeftoverRunners, _draining: threading.Event) -> None:
        reached.append("leftovers")
        listed.set()

    monkeypatch.setattr(Pool, "serve", serve)
    monkeypatch.setattr(LeftoverRunners, "watch", watch)
    monkeypatch.setattr(runnerd.subprocess, "Popen", lambda *args, **kwargs: None)
    return reached


@pytest.fixture(name="main")
def fixture_main(config_path, monkeypatch, caplog) -> Callable[[str], int]:
    """
    `runnerd.py run --config <host>.json`, from the command line.

    :return: a function that runs it as on the platform given, and returns its exit code.
    """
    caplog.set_level(logging.INFO, logger="runnerd")
    # main() replaces both hooks (UncaughtErrors.install): put back after the test.
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)

    def run(platform: str) -> int:
        monkeypatch.setattr(runnerd.sys, "platform", platform)
        monkeypatch.setattr(sys, "argv", ["runnerd.py", "run", "--config", config_path()])
        return runnerd.main()

    return run


@pytest.mark.parametrize("between_slots", ["name", "ports"])
def test_rules_loaded(cli, between_slots):
    """With both tables loaded, by either rule between slots, the check passes, and asks nft once."""
    cli.ruleset = nft_ruleset(between_slots)
    SlotRules().check()
    assert cli.program_calls == [LIST_RULESET]


def test_rules_loaded_twice(cli):
    """Rules loaded twice over (by a loader that didn't replace the table, say) are still loaded."""
    cli.ruleset["nftables"] += [item for item in cli.ruleset["nftables"] if "rule" in item]
    SlotRules().check()


def test_other_tables_dont_count(cli):
    """A table of the same name in another family, and chains of the same names in another table, aren't the rules."""
    for item in cli.ruleset["nftables"]:
        kind = kind_of(item)
        listed = item[kind]
        if listed.get("family") == "bridge":
            # table ip runnerd_slots, with a chain forward on the forward hook that drops.
            listed["family"] = "ip"
        elif kind == "table":
            # table inet filter, with the chains forward and input.
            listed["name"] = "filter"
        elif "table" in listed:
            listed["table"] = "filter"
    with pytest.raises(SlotRulesError) as raised:
        SlotRules().check()
    assert "no table inet runnerd_slots; no table bridge runnerd_slots" in str(raised.value)


@pytest.mark.parametrize("change, phrases", MISSING)
def test_check_names_what_is_missing(cli, change, phrases):
    """Each table, chain or drop that is missing is named, all of them in one error."""
    change(cli.ruleset)
    with pytest.raises(SlotRulesError) as raised:
        SlotRules().check()
    message = str(raised.value)
    assert message.startswith("the slots' firewall rules aren't all loaded: ")
    assert message.endswith("; ".join(phrases)), message


def test_check_names_everything_missing_at_once(cli):
    """A chain missing in one table and a flushed chain in the other are both named."""
    without_chain(cli.ruleset, "inet", "input")
    without_rules(cli.ruleset, "bridge", "forward")
    with pytest.raises(SlotRulesError) as raised:
        SlotRules().check()
    assert str(raised.value).endswith(
        "no chain input in table inet runnerd_slots; "
        "chain forward in table bridge runnerd_slots has 0 of its 1 rules that drop"
    )


@pytest.mark.parametrize("answer, phrase", NO_ANSWER)
def test_check_fails_when_nft_cant_say(cli, answer, phrase):
    """When nft is missing, fails, or prints anything but a ruleset in JSON, the check fails: it never passes."""
    cli.programs[runnerd.NFT] = answer
    with pytest.raises(SlotRulesError) as raised:
        SlotRules().check()
    assert str(raised.value).startswith("can't check the slots' firewall rules: ")
    assert phrase in str(raised.value)


def test_check_fails_when_nft_hangs(cli):
    """nft gets NFT_SECONDS; one that takes longer is killed, and the check fails."""
    cli.takes = lambda argv, _timeout: runnerd.NFT_SECONDS if argv[0] == runnerd.NFT else 0.0
    with pytest.raises(SlotRulesError, match=f"nft --json list ruleset took over {runnerd.NFT_SECONDS} s"):
        SlotRules().check()


def test_check_asks_the_nft_it_is_given(monkeypatch):
    """The check runs the nft it's given, by its path, with nothing on its standard input."""
    seen = {}

    def run(argv: List[str], **kwargs) -> subprocess.CompletedProcess:
        seen.update(argv=argv, **kwargs)
        return subprocess.CompletedProcess(argv, 0, '{"nftables": []}', "")

    monkeypatch.setattr(runnerd.subprocess, "run", run)
    with pytest.raises(SlotRulesError, match="no table inet runnerd_slots"):
        SlotRules("/opt/nft").check()
    assert seen["argv"] == ["/opt/nft", "--json", "list", "ruleset"]
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["timeout"] == runnerd.NFT_SECONDS


@pytest.mark.parametrize("between_slots", ["name", "ports"])
def test_run_on_linux_goes_on_with_the_rules_loaded(cli, started, main, caplog, between_slots):
    """On Linux, with the rules loaded, `run` checks them once, before anything else, and goes on to its slots."""
    cli.ruleset = nft_ruleset(between_slots)
    assert main("linux") == 0
    assert started == ["leftovers", "slots"]
    assert cli.program_calls == [LIST_RULESET]
    assert "firewall rules" not in caplog.text


@pytest.mark.parametrize("change, phrases", MISSING)
def test_run_on_linux_starts_no_slot_without_the_rules(cli, started, main, caplog, change, phrases):
    """
    On Linux, with a table, a chain or a drop missing, `run` exits 1: no slot has started, no multipass command has
    run, GitHub hasn't been asked, and the log names what is missing, in one line, without a traceback.
    """
    change(cli.ruleset)
    assert main("linux") == 1
    assert not started
    assert not cli.calls
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].levelno == logging.ERROR and errors[0].exc_info is None
    message = errors[0].getMessage()
    assert message.startswith("starting no slot: the slots' firewall rules aren't all loaded: ")
    for phrase in phrases:
        assert phrase in message
    assert "runnerd-slot-rules" in message, "the log says what loads the rules"


@pytest.mark.parametrize("answer, phrase", NO_ANSWER)
def test_run_on_linux_starts_no_slot_when_nft_cant_say(cli, started, main, caplog, answer, phrase):
    """On Linux, when nft is missing, fails or prints something unexpected, `run` exits 1 the same way."""
    cli.programs[runnerd.NFT] = answer
    assert main("linux") == 1
    assert not started
    assert not cli.calls
    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].startswith("starting no slot: can't check the slots' firewall rules: ")
    assert phrase in errors[0]


def test_run_raises_before_anything_else(cli, started, config_path, monkeypatch):
    """run() itself raises SlotRulesError, for main() to turn into the exit code: nothing has started by then."""
    monkeypatch.setattr(runnerd.sys, "platform", "linux")
    without_table(cli.ruleset, "bridge")
    with pytest.raises(SlotRulesError, match="no table bridge runnerd_slots"):
        runnerd.run(runnerd.Config(config_path()), runnerd.Multipass("multipass"))
    assert not started
    assert not cli.calls


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_run_on_mac_and_windows_doesnt_check(cli, started, main, platform):
    """On a Mac and on Windows there are no such rules: `run` never runs nft, and starts its slots as before."""
    cli.ruleset = {"nftables": []}
    cli.programs[runnerd.NFT] = nft_missing
    assert main(platform) == 0
    assert started == ["leftovers", "slots"]
    assert not [call for call in cli.program_calls if call[0] == runnerd.NFT]


@pytest.mark.parametrize("command", ["build", "status", "destroy"])
def test_other_commands_dont_check(cli, config_path, monkeypatch, command):
    """Only `run` checks the rules: build, status and destroy run without them, on Linux too."""
    monkeypatch.setattr(runnerd.sys, "platform", "linux")
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    monkeypatch.setattr(sys, "argv", ["runnerd.py", command, "--config", config_path()])
    cli.programs[runnerd.NFT] = nft_missing
    cli.instances.update({"mac-1": "Stopped", "mac-2": "Stopped"})
    assert runnerd.main() == 0
    assert not cli.program_calls
