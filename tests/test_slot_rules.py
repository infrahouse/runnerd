"""
Tests for the check of the slots' firewall rules: on Linux, `run` starts no slot unless nft lists both tables as their
files define them, and exits 1 saying what differs. Mac and Windows don't check.

nft is the FakeMultipassCLI's: it prints cli.listing, which starts as what nft printed on a host with the rules loaded.
"""

import logging
import subprocess
import sys
import threading
from typing import Callable, List, Tuple

import pytest
from conftest import FakeMultipassCLI, NftListing

import runnerd
from runnerd import LeftoverRunners, Pool, SlotRules, SlotRulesError

LIST_RULESET = [runnerd.NFT, "--json", "list", "ruleset"]
NOT_LOADED = "the slots' firewall rules aren't loaded as they ship: "
INET = "table inet runnerd_slots"
BRIDGE = "table bridge runnerd_slots"
# The rules, as the check names them.
PRIVATE_DROP = '`iifname "mpqemubr*" ip daddr @private drop`'
IPV6_DROP = '`iifname "mpqemubr*" meta nfproto ipv6 drop`'
ESTABLISHED = '`iifname "mpqemubr*" ct state established,related accept`'
DNS_AND_DHCP = '`iifname "mpqemubr*" udp dport { 53, 67 } accept`'
LAST_DROP = '`iifname "mpqemubr*" drop`'
BETWEEN_SLOTS = '`meta ibrname "mpqemubr*" drop` or `iifname "tap-*" oifname "tap-*" drop`'
ACCEPT = {"accept": None}
COUNTER = {"counter": {"packets": 0, "bytes": 0}}
PORTS_RULE = [
    {"match": {"op": "==", "left": {"meta": {"key": "iifname"}}, "right": "tap-*"}},
    {"match": {"op": "==", "left": {"meta": {"key": "oifname"}}, "right": "tap-*"}},
    {"drop": None},
]

# What can be missing of the rules, or weakened in them: each with the change to nft's listing that makes it so, and
# what the check must say of it.
DIFFERENCES = [
    pytest.param(lambda listing: listing.without_table("inet"), [f"no {INET}"], id="no-inet-table"),
    pytest.param(lambda listing: listing.without_table("bridge"), [f"no {BRIDGE}"], id="no-bridge-table"),
    pytest.param(
        lambda listing: (listing.without_table("inet"), listing.without_table("bridge")),
        [f"no {INET}", f"no {BRIDGE}"],
        id="no-table",
    ),
    # nft flush ruleset.
    pytest.param(lambda listing: listing.empty(), [f"no {INET}", f"no {BRIDGE}"], id="empty-ruleset"),
    # nft add table inet runnerd_slots '{ flags dormant; }': nftables 1.0.9 lists the flags, by the family's name.
    pytest.param(
        lambda listing: listing.table("inet").update(flags="inet"),
        [f"{INET} has flags, as a dormant table does: its file sets none"],
        id="inet-table-dormant",
    ),
    # The same of the bridge table: there 1.0.9 lists the table's name as its flags.
    pytest.param(
        lambda listing: listing.table("bridge").update(flags="runnerd_slots"),
        [f"{BRIDGE} has flags, as a dormant table does: its file sets none"],
        id="bridge-table-dormant",
    ),
    pytest.param(
        lambda listing: listing.table("inet").update(flags=["dormant"]),
        [f"{INET} has flags, as a dormant table does: its file sets none"],
        id="inet-table-dormant-by-that-name",
    ),
    pytest.param(
        lambda listing: listing.table("bridge").update(owner=1234),
        [
            f"{BRIDGE} isn't as its file defines it: "
            'nft lists [{"family": "bridge", "name": "runnerd_slots", "owner": 1234}]'
        ],
        id="bridge-table-with-something-else",
    ),
    pytest.param(lambda listing: listing.remove(listing.private()), [f"no set private in {INET}"], id="no-private-set"),
    # nft flush set inet runnerd_slots private: a set that holds nothing is listed without elements.
    pytest.param(
        lambda listing: listing.private().pop("elem"),
        [f"set private in {INET} lacks 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16"],
        id="private-set-emptied",
    ),
    # nft delete element inet runnerd_slots private '{ 169.254.0.0/16 }': the metadata service is reachable again.
    pytest.param(
        lambda listing: listing.without_prefix("169.254.0.0"),
        [f"set private in {INET} lacks 169.254.0.0/16"],
        id="private-set-without-link-local",
    ),
    pytest.param(
        lambda listing: listing.private()["elem"][0]["prefix"].update(len=16),
        [f"set private in {INET} lacks 10.0.0.0/8", f"set private in {INET} also holds 10.0.0.0/16"],
        id="private-set-with-a-narrower-prefix",
    ),
    pytest.param(
        lambda listing: listing.private()["elem"].append("8.8.8.8"),
        [f"set private in {INET} also holds 8.8.8.8"],
        id="private-set-with-one-more-address",
    ),
    pytest.param(
        lambda listing: listing.private().update(type="ipv6_addr"),
        [f"set private in {INET} isn't `type ipv4_addr; flags interval`"],
        id="private-set-of-another-type",
    ),
    pytest.param(
        lambda listing: listing.without_chain("inet", "forward"),
        [f"no chain forward in {INET}"],
        id="no-inet-forward-chain",
    ),
    pytest.param(
        lambda listing: listing.without_chain("inet", "input"), [f"no chain input in {INET}"], id="no-inet-input-chain"
    ),
    pytest.param(
        lambda listing: listing.without_chain("bridge", "forward"),
        [f"no chain forward in {BRIDGE}"],
        id="no-bridge-forward-chain",
    ),
    pytest.param(
        lambda listing: listing.rehook("inet", "input", ""),
        [f"chain input in {INET} isn't `type filter hook input priority -10; policy accept;`"],
        id="inet-input-chain-on-no-hook",
    ),
    pytest.param(
        lambda listing: listing.rehook("bridge", "forward", "input"),
        [f"chain forward in {BRIDGE} isn't `type filter hook forward priority 0; policy accept;`"],
        id="bridge-forward-chain-on-another-hook",
    ),
    pytest.param(
        lambda listing: listing.chain("inet", "forward").update(prio=0),
        [f"chain forward in {INET} isn't `type filter hook forward priority -10; policy accept;`"],
        id="inet-forward-chain-at-another-priority",
    ),
    pytest.param(
        lambda listing: listing.chain("inet", "input").update(type="nat"),
        [f"chain input in {INET} isn't `type filter hook input priority -10; policy accept;`"],
        id="inet-input-chain-of-another-type",
    ),
    # nft flush chain inet runnerd_slots forward.
    pytest.param(
        lambda listing: listing.without_rules("inet", "forward"),
        [f"chain forward in {INET} lacks its rule 1, {PRIVATE_DROP}"],
        id="inet-forward-chain-flushed",
    ),
    pytest.param(
        lambda listing: listing.without_rules("inet", "forward", keep=1),
        [f"chain forward in {INET} lacks its rule 2, {IPV6_DROP}"],
        id="inet-forward-chain-without-its-ipv6-drop",
    ),
    pytest.param(
        lambda listing: listing.without_rules("inet", "input", keep=3),
        [f"chain input in {INET} lacks its rule 4, {LAST_DROP}"],
        id="inet-input-chain-without-its-drop",
    ),
    pytest.param(
        lambda listing: listing.without_rules("bridge", "forward"),
        [f"chain forward in {BRIDGE} lacks its rule 1, {BETWEEN_SLOTS}"],
        id="bridge-forward-chain-flushed",
    ),
    pytest.param(
        lambda listing: listing.rule("inet", "forward", 1).update(expr=listing.rule("inet", "forward", 2)["expr"]),
        [f"chain forward in {INET}: its rule 1 isn't {PRIVATE_DROP}"],
        id="the-ipv6-drop-twice-and-no-private-drop",
    ),
    pytest.param(
        lambda listing: listing.remove(listing.rule("inet", "input", 2)),
        [f"chain input in {INET}: its rule 2 isn't {DNS_AND_DHCP}"],
        id="inet-input-chain-without-dns-and-dhcp",
    ),
    pytest.param(
        lambda listing: listing.rule("inet", "input", 2)["expr"][1]["match"]["right"]["set"].append(22),
        [f"chain input in {INET}: its rule 2 isn't {DNS_AND_DHCP}"],
        id="ssh-accepted-with-dns-and-dhcp",
    ),
    pytest.param(
        lambda listing: listing.retarget("inet", "input", 4, "virbr*"),
        [f"chain input in {INET}: its rule 4 isn't {LAST_DROP}"],
        id="the-last-drop-for-another-bridge",
    ),
    pytest.param(
        lambda listing: listing.retarget("bridge", "forward", 1, "virbr*"),
        [f"chain forward in {BRIDGE}: its rule 1 isn't {BETWEEN_SLOTS}"],
        id="the-rule-between-slots-for-another-bridge",
    ),
    # nft insert rule inet runnerd_slots input accept: every later rule of the chain is dead.
    pytest.param(
        lambda listing: listing.insert_rule("inet", "input", 1, [ACCEPT]),
        [f"chain input in {INET}: its rule 1 isn't {ESTABLISHED}"],
        id="an-accept-before-the-rules",
    ),
    pytest.param(
        lambda listing: listing.insert_rule("inet", "input", 4, [ACCEPT]),
        [f"chain input in {INET}: its rule 4 isn't {LAST_DROP}"],
        id="an-accept-before-the-last-drop",
    ),
    pytest.param(
        lambda listing: listing.set_verdict("inet", "forward", 1, {"drop": False}),
        [f"chain forward in {INET}: its rule 1 isn't {PRIVATE_DROP}"],
        id="a-drop-that-is-false",
    ),
    pytest.param(
        lambda listing: listing.set_verdict("bridge", "forward", 1, ACCEPT),
        [f"chain forward in {BRIDGE}: its rule 1 isn't {BETWEEN_SLOTS}"],
        id="the-rule-between-slots-accepts",
    ),
    # nft add rule inet runnerd_slots forward counter.
    pytest.param(
        lambda listing: listing.insert_rule("inet", "forward", 3, [COUNTER]),
        [f"chain forward in {INET} has 3 rules, where its file has 2"],
        id="one-more-rule-in-a-chain",
    ),
    pytest.param(
        lambda listing: listing.insert_rule("bridge", "forward", 2, PORTS_RULE),
        [f"chain forward in {BRIDGE} has 2 rules, where its file has 1"],
        id="both-rules-between-slots",
    ),
    pytest.param(
        lambda listing: listing.objects.extend([item for item in listing.objects if "rule" in item]),
        [
            f"chain forward in {INET} has 4 rules, where its file has 2",
            f"chain input in {INET} has 8 rules, where its file has 4",
            f"chain forward in {BRIDGE} has 2 rules, where its file has 1",
        ],
        id="every-rule-twice",
    ),
    pytest.param(
        lambda listing: (listing.without_chain("inet", "input"), listing.without_rules("bridge", "forward")),
        [f"no chain input in {INET}", f"chain forward in {BRIDGE} lacks its rule 1, {BETWEEN_SLOTS}"],
        id="a-difference-in-each-table",
    ),
]


class NoAnswer:
    """What the fake's nft answers with when it can't list the ruleset."""

    @staticmethod
    def missing(_args: List[str]) -> Tuple[int, str, str]:
        """
        nft isn't installed.

        :raises FileNotFoundError: as subprocess.run does for a program that isn't there.
        """
        raise FileNotFoundError(2, "No such file or directory", runnerd.NFT)

    @staticmethod
    def printing(output: str) -> Callable[[List[str]], Tuple[int, str, str]]:
        """
        :param output: what nft prints.
        :return: an nft that prints it, and exits 0.
        """
        return lambda _args: (0, output, "")

    @staticmethod
    def failing(code: int, error: str) -> Callable[[List[str]], Tuple[int, str, str]]:
        """
        :param code: nft's exit code.
        :param error: what it prints on standard error.
        :return: an nft that fails so.
        """
        return lambda _args: (code, "", error)


# How nft can fail to say, each as the fake's answer for nft, and what the check must say of it.
NO_ANSWER = [
    pytest.param(NoAnswer.missing, f"could not run {runnerd.NFT}", id="nft-missing"),
    pytest.param(
        NoAnswer.failing(1, "Operation not permitted (you must be root)\n"),
        "nft --json list ruleset exited 1: Operation not permitted (you must be root)",
        id="nft-fails",
    ),
    pytest.param(NoAnswer.printing(""), "printed something unexpected", id="nft-prints-nothing"),
    pytest.param(
        NoAnswer.printing("table inet runnerd_slots {\n}\n"), "printed something unexpected", id="nft-prints-text"
    ),
    pytest.param(NoAnswer.printing("{}"), "printed something unexpected", id="json-without-nftables"),
    pytest.param(NoAnswer.printing("[]"), "printed something unexpected", id="json-list"),
    pytest.param(NoAnswer.printing('{"nftables": {}}'), "printed something unexpected", id="nftables-not-a-list"),
    pytest.param(
        NoAnswer.printing('{"nftables": ["table"]}'), "printed something unexpected", id="nftables-of-strings"
    ),
]


@pytest.fixture(name="started")
def fixture_started(monkeypatch: pytest.MonkeyPatch) -> List[str]:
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
def fixture_main(
    config_path: Callable[..., str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> Callable[[str], int]:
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
def test_rules_loaded(cli: FakeMultipassCLI, between_slots: str) -> None:
    """With both tables loaded, by either rule between slots, the check passes, and asks nft once."""
    cli.listing = NftListing(between_slots)
    SlotRules().check()
    assert cli.program_calls == [LIST_RULESET]


def test_handles_arent_compared(cli: FakeMultipassCLI) -> None:
    """Handles count up with every load: whatever they are, the rules are the rules."""
    for number, item in enumerate(cli.listing.objects[1:], start=100):
        next(iter(item.values()))["handle"] = number
    SlotRules().check()


def test_what_cant_undo_a_drop_isnt_compared(cli: FakeMultipassCLI) -> None:
    """
    Another chain in a table, with rules of its own, and a comment on a rule are no part of what the files load, and
    can't undo a drop: the rules are still loaded.
    """
    cli.listing.objects.append({"chain": {"family": "inet", "table": "runnerd_slots", "name": "extra", "handle": 11}})
    cli.listing.insert_rule("inet", "extra", 1, [ACCEPT])
    cli.listing.rule("bridge", "forward", 1)["comment"] = "between slots"
    SlotRules().check()


def test_other_tables_dont_count(cli: FakeMultipassCLI) -> None:
    """A table of the same name in another family, and chains of the same names in another table, aren't the rules."""
    for item in cli.listing.objects:
        kind, listed = next(iter(item.items()))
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
    assert str(raised.value) == f"{NOT_LOADED}no {INET}; no {BRIDGE}"


def test_other_tables_dont_get_in_the_way(cli: FakeMultipassCLI) -> None:
    """The host's other tables, Multipass's own among them, are none of the check's business."""
    cli.listing.objects += [
        {"table": {"family": "ip", "name": "filter", "handle": 1}},
        {
            "chain": {
                "family": "ip",
                "table": "filter",
                "name": "forward",
                "handle": 1,
                "type": "filter",
                "hook": "input",
            }
        },
        {"rule": {"family": "ip", "table": "filter", "chain": "forward", "handle": 2, "expr": [ACCEPT]}},
        {"table": {"family": "inet", "name": "multipass", "handle": 2, "flags": ["dormant"]}},
    ]
    SlotRules().check()


@pytest.mark.parametrize("change, phrases", DIFFERENCES)
def test_check_names_what_differs(
    cli: FakeMultipassCLI, change: Callable[[NftListing], object], phrases: List[str]
) -> None:
    """Each table, set, chain or rule that is missing or weakened is named, all of them in one error."""
    change(cli.listing)
    with pytest.raises(SlotRulesError) as raised:
        SlotRules().check()
    assert str(raised.value) == NOT_LOADED + "; ".join(phrases)


@pytest.mark.parametrize("answer, phrase", NO_ANSWER)
def test_check_fails_when_nft_cant_say(
    cli: FakeMultipassCLI, answer: Callable[[List[str]], Tuple[int, str, str]], phrase: str
) -> None:
    """When nft is missing, fails, or prints anything but a ruleset in JSON, the check fails: it never passes."""
    cli.programs[runnerd.NFT] = answer
    with pytest.raises(SlotRulesError) as raised:
        SlotRules().check()
    assert str(raised.value).startswith("can't check the slots' firewall rules: ")
    assert phrase in str(raised.value)


def test_check_fails_when_nft_hangs(cli: FakeMultipassCLI) -> None:
    """nft gets NFT_SECONDS; one that takes longer is killed, and the check fails."""
    cli.takes = lambda argv, _timeout: runnerd.NFT_SECONDS if argv[0] == runnerd.NFT else 0.0
    with pytest.raises(SlotRulesError, match=f"nft --json list ruleset took over {runnerd.NFT_SECONDS} s"):
        SlotRules().check()


def test_check_asks_the_nft_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check runs the nft it's given, by its path, with nothing on its standard input."""
    seen = {}

    def run(argv: List[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.update(argv=argv, **kwargs)
        return subprocess.CompletedProcess(argv, 0, '{"nftables": []}', "")

    monkeypatch.setattr(runnerd.subprocess, "run", run)
    with pytest.raises(SlotRulesError, match=f"no {INET}"):
        SlotRules("/opt/nft").check()
    assert seen["argv"] == ["/opt/nft", "--json", "list", "ruleset"]
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["timeout"] == runnerd.NFT_SECONDS


@pytest.mark.parametrize("between_slots", ["name", "ports"])
def test_run_on_linux_goes_on_with_the_rules_loaded(
    cli: FakeMultipassCLI,
    started: List[str],
    main: Callable[[str], int],
    caplog: pytest.LogCaptureFixture,
    between_slots: str,
) -> None:
    """On Linux, with the rules loaded, `run` checks them once, before anything else, and goes on to its slots."""
    cli.listing = NftListing(between_slots)
    assert main("linux") == 0
    assert started == ["leftovers", "slots"]
    assert cli.program_calls == [LIST_RULESET]
    assert "firewall rules" not in caplog.text


@pytest.mark.parametrize("change, phrases", DIFFERENCES)
def test_run_on_linux_starts_no_slot_without_the_rules(
    cli: FakeMultipassCLI,
    started: List[str],
    main: Callable[[str], int],
    caplog: pytest.LogCaptureFixture,
    change: Callable[[NftListing], object],
    phrases: List[str],
) -> None:
    """
    On Linux, with a table, the set, a chain or a rule missing or weakened, `run` exits 1: no slot has started, no
    multipass command has run, GitHub hasn't been asked, and the log names what differs, in one line, without a
    traceback.
    """
    change(cli.listing)
    assert main("linux") == 1
    assert not started
    assert not cli.calls
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].levelno == logging.ERROR and errors[0].exc_info is None
    message = errors[0].getMessage()
    assert message.startswith("starting no slot: " + NOT_LOADED + "; ".join(phrases)), message
    assert "runnerd-slot-rules" in message, "the log says what loads the rules"


@pytest.mark.parametrize("answer, phrase", NO_ANSWER)
def test_run_on_linux_starts_no_slot_when_nft_cant_say(
    cli: FakeMultipassCLI,
    started: List[str],
    main: Callable[[str], int],
    caplog: pytest.LogCaptureFixture,
    answer: Callable[[List[str]], Tuple[int, str, str]],
    phrase: str,
) -> None:
    """On Linux, when nft is missing, fails or prints something unexpected, `run` exits 1 the same way."""
    cli.programs[runnerd.NFT] = answer
    assert main("linux") == 1
    assert not started
    assert not cli.calls
    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].startswith("starting no slot: can't check the slots' firewall rules: ")
    assert phrase in errors[0]


def test_run_raises_before_anything_else(
    cli: FakeMultipassCLI, started: List[str], config_path: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """run() itself raises SlotRulesError, for main() to turn into the exit code: nothing has started by then."""
    monkeypatch.setattr(runnerd.sys, "platform", "linux")
    cli.listing.without_table("bridge")
    with pytest.raises(SlotRulesError, match=f"no {BRIDGE}"):
        runnerd.run(runnerd.Config(config_path()), runnerd.Multipass("multipass"))
    assert not started
    assert not cli.calls


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_run_on_mac_and_windows_doesnt_check(
    cli: FakeMultipassCLI, started: List[str], main: Callable[[str], int], platform: str
) -> None:
    """On a Mac and on Windows there are no such rules: `run` never runs nft, and starts its slots as before."""
    cli.listing.empty()
    cli.programs[runnerd.NFT] = NoAnswer.missing
    assert main(platform) == 0
    assert started == ["leftovers", "slots"]
    assert not [call for call in cli.program_calls if call[0] == runnerd.NFT]


@pytest.mark.parametrize("command", ["build", "status", "destroy"])
def test_other_commands_dont_check(
    cli: FakeMultipassCLI, config_path: Callable[..., str], monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Only `run` checks the rules: build, status and destroy run without them, on Linux too."""
    monkeypatch.setattr(runnerd.sys, "platform", "linux")
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    monkeypatch.setattr(sys, "argv", ["runnerd.py", command, "--config", config_path()])
    cli.programs[runnerd.NFT] = NoAnswer.missing
    cli.instances.update({"mac-1": "Stopped", "mac-2": "Stopped"})
    assert runnerd.main() == 0
    assert not cli.program_calls
