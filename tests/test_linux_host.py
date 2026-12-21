"""
Tests that pin what a Linux host's files (linux/) must keep, so that an edit that breaks one of these fails here:

- the slots' firewall rules, as they were tested on EC2 (SEC-92): the private set, IPv6 dropped, only DNS and DHCP let
  through to the host, and the rule between slots, by the bridge's name or by the ports' names;
- the loader: the order it loads them in, and its fallback;
- the check of Multipass's names for its bridge and its ports: it goes by the probe VM's own port, not by the stopped
  slots' ports that stay on the bridge, it passes only on the names the rules go by, and it deletes no VM but the one
  its own launch made;
- the two systemd units: the rules load before Multipass starts, neither Multipass nor runnerd starts without them,
  and a stop drains runnerd instead of killing it;
- the README's Linux setup, and its table of what goes where on a host, which an image and configuration management
  install by: the paths are the ones the units and the loader name, and no job is taken before the setup's checks.

The files are read as text: nothing here loads a rule, starts a unit or launches a VM, except the last test, which asks
a real nft to check the files where there is one to ask (Linux, as root). The tests that run the loader or the names
check need bash: on Windows they are skipped.
"""

import fnmatch
import ipaddress
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

import pytest

import runnerd
from runnerd import SlotRules

REPOSITORY = pathlib.Path(__file__).parent.parent
LINUX = REPOSITORY / "linux"
RULES_FILES = ["slots.nft", "slots-bridge-name.nft", "slots-bridge-ports.nft"]
# The private IPv4 ranges a slot must not reach through the host, as tested.
PRIVATE = ["10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"]
MULTIPASSD = "snap.multipass.multipassd.service"
RULES_UNIT = "runnerd-slot-rules.service"
NAMES_CHECK = "runnerd-check-names"
needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="runs a bash script of linux/")


class RulesFile:
    """One of linux/*.nft, without its comments: the statements before its table, and the table's sets and chains."""

    def __init__(self, name: str) -> None:
        """
        :param name: the file, in linux/.
        """
        self.path = LINUX / name
        lines = [line.strip() for line in self.path.read_text(encoding="utf-8").splitlines()]
        # Every line that isn't blank or a comment.
        self.statements: List[str] = [line for line in lines if line and not line.startswith("#")]
        opening = next(i for i, line in enumerate(self.statements) if re.fullmatch(r"table \w+ \w+ \{", line))
        # The statements before the table's block.
        self.before: List[str] = self.statements[:opening]
        _, self.family, self.table, _ = self.statements[opening].split()
        # By name: the lines of each set and of each chain, in order.
        self.sets: Dict[str, List[str]] = {}
        self.chains: Dict[str, List[str]] = {}
        block = None
        for line in self.statements[opening + 1 :]:
            header = re.fullmatch(r"(set|chain) (\w+) \{", line)
            if header:
                assert block is None, f"{name}: {line} inside another block"
                block = (self.sets if header.group(1) == "set" else self.chains).setdefault(header.group(2), [])
            elif line == "}":
                block = None
            else:
                assert block is not None, f"{name}: {line!r} is in no set or chain"
                block.append(line)
        assert self.statements[-1] == "}", name
        assert self.statements.count("}") == 1 + len(self.sets) + len(self.chains), name

    def rules(self, chain: str) -> List[str]:
        """
        :param chain: one of the table's chains.
        :return: the chain's rules, in order: its lines after the one with its hook.
        """
        return self.chains[chain][1:]

    def private(self) -> List[str]:
        """
        :return: the elements of the table's set, private.
        """
        return re.fullmatch(r"elements = \{ (.+) \}", self.sets["private"][2]).group(1).split(", ")


class UnitFile:
    """One of linux/*.service: its settings, by section."""

    def __init__(self, name: str) -> None:
        """
        :param name: the file, in linux/.
        """
        # By section and setting: the setting's values, one per line that sets it, as systemd adds them up.
        self.sections: Dict[str, Dict[str, List[str]]] = {}
        section = None
        for line in (LINUX / name).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("["):
                section = self.sections.setdefault(line.strip("[]"), {})
                continue
            key, _, value = line.partition("=")
            assert section is not None and value, f"{name}: {line!r}"
            section.setdefault(key.strip(), []).append(value.strip())

    def values(self, section: str, key: str) -> List[str]:
        """
        :param section: Unit, Service or Install.
        :param key: a setting.
        :return: the setting's values, one per line that sets it; none when no line does.
        """
        return self.sections[section].get(key, [])

    def words(self, section: str, key: str) -> List[str]:
        """
        :param section: Unit, Service or Install.
        :param key: a setting that lists units, such as After.
        :return: the units it lists, over all the lines that set it.
        """
        return [word for value in self.values(section, key) for word in value.split()]


class Loader:  # pylint: disable=too-few-public-methods
    """
    linux/runnerd-slot-rules, run with an nft that loads nothing: it records the file it is given, and fails for the
    files a test has it refuse.
    """

    def __init__(self, directory: pathlib.Path) -> None:
        """
        :param directory: where the nft goes, and the record of its calls.
        """
        self.calls = directory / "calls"
        self.nft = directory / "nft"
        self.nft.write_text(
            "#!/bin/bash\n"
            f'echo "$*" >> "{self.calls}"\n'
            '[ "$1" = -f ] || exit 64\n'
            'for refused in $NFT_REFUSES; do [ "$(basename "$2")" = "$refused" ] && exit 1; done\n'
            "exit 0\n",
            encoding="utf-8",
        )
        self.nft.chmod(0o755)

    def run(self, *refuses: str) -> Tuple[subprocess.CompletedProcess, List[str]]:
        """
        Runs the loader.

        :param refuses: the rules files that nft fails for.
        :return: the finished loader, and what nft was called with, a line per call, in order.
        """
        self.calls.write_text("", encoding="utf-8")
        env = dict(os.environ, RUNNERD_NFT=str(self.nft), RUNNERD_RULES="/etc/runnerd", NFT_REFUSES=" ".join(refuses))
        loader = subprocess.run(
            ["bash", str(LINUX / "runnerd-slot-rules")], env=env, capture_output=True, text=True, check=False
        )
        return loader, self.calls.read_text(encoding="utf-8").splitlines()


class NamesCheck:  # pylint: disable=too-few-public-methods
    """
    linux/runnerd-check-names, run with a bridge and a multipass that touch nothing. The bridge prints the listings a
    test gives it, the first before the launch and the second after it; multipass records its commands, and its launch
    and its delete exit as the test says.

    The check names its VM afresh for each run: run() puts PROBE in its place, in the commands and in the output.
    """

    PROBE = "runnerd-names-<id>"
    # The commands that launch and delete the probe VM, as the check runs them.
    LAUNCH = f"multipass launch noble --name {PROBE} --cpus 1 --memory 1G --disk 5G"
    DELETE = f"multipass delete --purge {PROBE}"

    def __init__(self, directory: pathlib.Path) -> None:
        """
        :param directory: where the bridge and the multipass go, with the listings and the record of the calls.
        """
        self.directory = directory
        self.calls = directory / "calls"
        bridge = directory / "bridge"
        bridge.write_text(
            "#!/bin/bash\n"
            f'echo "bridge $*" >> "{self.calls}"\n'
            f'n=$(grep -c "^bridge " "{self.calls}")\n'
            f'cat "{directory}/listing-$n"\n',
            encoding="utf-8",
        )
        multipass = directory / "multipass"
        multipass.write_text(
            "#!/bin/bash\n"
            f'echo "multipass $*" >> "{self.calls}"\n'
            'case "$1" in\n'
            "    launch)\n"
            '        [ "$LAUNCH_EXITS" = 0 ] || echo "launch failed: instance \\"$4\\" already exists" >&2\n'
            '        exit "$LAUNCH_EXITS" ;;\n'
            "    delete)\n"
            '        [ "$DELETE_EXITS" = 0 ] || echo "delete failed: cannot connect to the multipass socket" >&2\n'
            '        exit "$DELETE_EXITS" ;;\n'
            "esac\n"
            "exit 0\n",
            encoding="utf-8",
        )
        for program in (bridge, multipass):
            program.chmod(0o755)
        # The name the last run gave its VM, as its launch command had it; None when it launched nothing.
        self.probe: Optional[str] = None

    def run(
        self, before: List[str], after: List[str], launch_exits: int = 0, delete_exits: int = 0
    ) -> Tuple[subprocess.CompletedProcess, List[str]]:
        """
        Runs the check.

        :param before: what `bridge link show` prints before the launch, a line per port.
        :param after: what it prints after the launch.
        :param launch_exits: multipass launch's exit code.
        :param delete_exits: multipass delete's exit code.
        :return: the finished check, and the commands it ran, a line each, in order: both with PROBE for the VM's name.
        """
        for number, listing in enumerate((before, after), start=1):
            (self.directory / f"listing-{number}").write_text(
                "".join(f"{line}\n" for line in listing), encoding="utf-8"
            )
        self.calls.write_text("", encoding="utf-8")
        env = dict(
            os.environ,
            RUNNERD_BRIDGE=str(self.directory / "bridge"),
            RUNNERD_MULTIPASS=str(self.directory / "multipass"),
            LAUNCH_EXITS=str(launch_exits),
            DELETE_EXITS=str(delete_exits),
        )
        check = subprocess.run(["bash", str(LINUX / NAMES_CHECK)], env=env, capture_output=True, text=True, check=False)
        calls = [line.replace(str(self.directory) + "/", "") for line in self.calls.read_text().splitlines()]
        launched = [re.fullmatch(r"multipass launch noble --name (\S+) .*", call) for call in calls]
        names = [match.group(1) for match in launched if match]
        assert len(names) <= 1, calls
        self.probe = names[0] if names else None
        if self.probe is None:
            return check, calls
        assert re.fullmatch(r"runnerd-names-[0-9a-f]{8}", self.probe), self.probe

        def anonymous(said: str) -> str:
            return said.replace(self.probe, self.PROBE)

        check = subprocess.CompletedProcess(
            check.args, check.returncode, anonymous(check.stdout), anonymous(check.stderr)
        )
        return check, [anonymous(call) for call in calls]

    @staticmethod
    def port(index: int, name: str, bridge: str, state: str) -> str:
        """
        :param index: the port's interface index.
        :param name: its name, as `bridge link show` prints it: tap-0a1b2c3d4e5, or tap-0a1b2c3d4e5@if2 for a veth.
        :param bridge: the bridge it is on.
        :param state: forwarding, disabled, learning, ...
        :return: the port's line, as iproute2 6.1 (Ubuntu 24.04) prints it.
        """
        flags = "BROADCAST,MULTICAST,UP,LOWER_UP" if state == "forwarding" else "NO-CARRIER,BROADCAST,MULTICAST,UP"
        return f"{index}: {name}: <{flags}> mtu 1500 master {bridge} state {state} priority 32 cost 100 "


class Readme:  # pylint: disable=too-few-public-methods
    """The README's Linux sections: the setup's steps, and the table of what goes where on a host."""

    def __init__(self) -> None:
        text = (REPOSITORY / "README.md").read_text(encoding="utf-8")
        self.setup, rest = text.split("## Setup: Linux\n", 1)[1].split("### What goes where on a Linux host\n", 1)
        self.table = rest.split("\n## ", 1)[0]

    def where(self) -> Dict[str, str]:
        """
        :return: by file in the repository, its path on the host, from the table's rows that name both.
        """
        return dict(re.findall(r"^\| `([^`]+)`[^|]*\| `([^`]+)`[^|]*\|", self.table, re.MULTILINE))


class RealNft:  # pylint: disable=too-few-public-methods
    """The host's own nft, for the one test that asks it."""

    @staticmethod
    def can_check() -> bool:
        """
        :return: whether a real nft can check the rules files here: on Linux, as root, with nft installed.
        """
        # os.geteuid: not on Windows.
        geteuid = getattr(os, "geteuid", None)
        on_linux_as_root = sys.platform.startswith("linux") and geteuid is not None and geteuid() == 0
        return on_linux_as_root and shutil.which(runnerd.NFT) is not None


@pytest.fixture(name="loader")
def fixture_loader(tmp_path: pathlib.Path) -> Loader:
    """
    :return: the loader, with an nft that loads nothing.
    """
    return Loader(tmp_path)


@pytest.fixture(name="names")
def fixture_names(tmp_path: pathlib.Path) -> NamesCheck:
    """
    :return: the names check, with a bridge and a multipass that touch nothing.
    """
    return NamesCheck(tmp_path)


# The ports on Multipass's bridge after the setup's step 6: three slots built and stopped. Multipass keeps a stopped
# VM's port on the bridge, down, until the VM is deleted.
STOPPED_SLOTS = [
    NamesCheck.port(5, "tap-5f0c1d2e3a4", "mpqemubrzone1", "disabled"),
    NamesCheck.port(6, "tap-6a7b8c9d0e1", "mpqemubrzone1", "disabled"),
    NamesCheck.port(7, "tap-7f6e5d4c3b2", "mpqemubrzone1", "disabled"),
]
# The probe VM's port, once its launch has returned.
PROBE = NamesCheck.port(9, "tap-0a1b2c3d4e5", "mpqemubrzone1", "forwarding")


def test_inet_table_is_the_one_tested() -> None:
    """slots.nft holds the inet table as SEC-92 tested it: its set and its two chains, rule for rule, in order."""
    tested = RulesFile("slots.nft")
    assert (tested.family, tested.table) == ("inet", "runnerd_slots")
    assert tested.sets == {
        "private": ["type ipv4_addr", "flags interval", "elements = { " + ", ".join(PRIVATE) + " }"],
    }
    assert tested.chains == {
        "forward": [
            "type filter hook forward priority -10; policy accept;",
            'iifname "mpqemubr*" ip daddr @private drop',
            'iifname "mpqemubr*" meta nfproto ipv6 drop',
        ],
        "input": [
            "type filter hook input priority -10; policy accept;",
            'iifname "mpqemubr*" ct state established,related accept',
            'iifname "mpqemubr*" udp dport { 53, 67 } accept',
            'iifname "mpqemubr*" tcp dport 53 accept',
            'iifname "mpqemubr*" drop',
        ],
    }


def test_a_slot_reaches_no_private_address_through_the_host() -> None:
    """
    What a slot sends through the host to a private IPv4 address is dropped: the set covers the VPC and its resolver,
    the instance metadata service, the slots' own bridge and every other private range, and no public address.
    """
    tested = RulesFile("slots.nft")
    assert sorted(tested.private()) == sorted(PRIVATE)
    assert 'iifname "mpqemubr*" ip daddr @private drop' in tested.rules("forward")
    private = [ipaddress.ip_network(element) for element in tested.private()]
    for address in ("10.0.0.2", "10.97.0.1", "100.64.0.1", "169.254.169.254", "169.254.169.253", "172.31.0.2"):
        assert any(ipaddress.ip_address(address) in network for network in private), address
    for address in ("192.168.1.1", "172.16.0.1", "10.255.255.255"):
        assert any(ipaddress.ip_address(address) in network for network in private), address
    for address in ("8.8.8.8", "140.82.112.3", "172.32.0.1", "100.128.0.1", "169.253.0.1", "11.0.0.1"):
        assert not any(ipaddress.ip_address(address) in network for network in private), address


def test_a_slot_has_no_ipv6_through_the_host_or_to_it() -> None:
    """IPv6 from a slot is dropped: through the host by the forward chain, to it by the input chain's last rule."""
    tested = RulesFile("slots.nft")
    assert 'iifname "mpqemubr*" meta nfproto ipv6 drop' in tested.rules("forward")
    assert tested.rules("input")[-1] == 'iifname "mpqemubr*" drop', "of either protocol: the table is inet"
    assert not [line for line in tested.rules("input") if "ip6" in line or "ipv6" in line or "icmpv6" in line]


def test_a_slot_reaches_the_host_for_dns_and_dhcp_only() -> None:
    """
    To the host itself a slot gets DNS (UDP and TCP 53) and DHCP (UDP 67) through, and the answers to what the host
    began. The chain's last rule drops the rest, and nothing is accepted after it or besides these.
    """
    tested = RulesFile("slots.nft")
    assert tested.chains["input"][0] == "type filter hook input priority -10; policy accept;"
    accepted = [line for line in tested.rules("input") if line.endswith(" accept")]
    assert accepted == [
        'iifname "mpqemubr*" ct state established,related accept',
        'iifname "mpqemubr*" udp dport { 53, 67 } accept',
        'iifname "mpqemubr*" tcp dport 53 accept',
    ]
    assert tested.rules("input") == accepted + ['iifname "mpqemubr*" drop']


def test_inet_chains_filter_only_the_slots_bridges() -> None:
    """Every rule of the inet table is for what comes in on Multipass's bridges: the host's own traffic passes."""
    tested = RulesFile("slots.nft")
    for name, chain in tested.chains.items():
        assert chain[0] == f"type filter hook {name} priority -10; policy accept;"
        for rule in tested.rules(name):
            assert rule.startswith('iifname "mpqemubr*" '), rule


def test_between_slots_by_the_bridges_name() -> None:
    """slots-bridge-name.nft drops what one slot sends another, on the bridge, by the bridge's name."""
    tested = RulesFile("slots-bridge-name.nft")
    assert (tested.family, tested.table, tested.sets) == ("bridge", "runnerd_slots", {})
    assert tested.chains == {
        "forward": ["type filter hook forward priority 0; policy accept;", 'meta ibrname "mpqemubr*" drop'],
    }


def test_between_slots_by_the_ports_names() -> None:
    """slots-bridge-ports.nft, the fallback, is the same table with the rule by the ports' names."""
    tested = RulesFile("slots-bridge-ports.nft")
    assert (tested.family, tested.table, tested.sets) == ("bridge", "runnerd_slots", {})
    assert tested.chains == {
        "forward": ["type filter hook forward priority 0; policy accept;", 'iifname "tap-*" oifname "tap-*" drop'],
    }


def test_the_patterns_match_what_multipass_names_its_bridges_and_ports() -> None:
    """
    Multipass 1.17 names its bridges mpqemubrzone1 to 3 and a slot's port tap-<11 hex digits>: every interface the
    rules name matches those, and none matches an interface of the host's own.
    """
    patterns = set()
    for name in RULES_FILES:
        for chain in RulesFile(name).chains.values():
            patterns.update(re.findall(r'"([^"]+)"', " ".join(chain)))
    assert patterns == {"mpqemubr*", "tap-*"}
    for bridge in ("mpqemubrzone1", "mpqemubrzone2", "mpqemubrzone3"):
        assert fnmatch.fnmatchcase(bridge, "mpqemubr*")
        assert not fnmatch.fnmatchcase(bridge, "tap-*")
    assert fnmatch.fnmatchcase("tap-0a1b2c3d4e5", "tap-*")
    for own in ("lo", "ens5", "eth0", "enp39s0", "docker0", "virbr0", "tap0"):
        assert not fnmatch.fnmatchcase(own, "mpqemubr*") and not fnmatch.fnmatchcase(own, "tap-*"), own


@pytest.mark.parametrize("name", RULES_FILES)
def test_each_file_replaces_its_own_table_and_nothing_else(name: str) -> None:
    """
    Each file deletes its table before it defines it, in one transaction, so that loading it again leaves the rules
    once. It touches no other table: no flush of the ruleset, which would take the host's other rules with it.
    """
    tested = RulesFile(name)
    assert tested.before == [
        f"table {tested.family} runnerd_slots",
        f"delete table {tested.family} runnerd_slots",
    ]
    assert not [line for line in tested.statements if line.startswith(("flush", "include", "add", "insert"))]
    assert len([line for line in tested.statements if line.startswith(("table", "delete"))]) == 3


@pytest.mark.parametrize("name", RULES_FILES)
def test_runnerd_checks_for_what_the_files_load(name: str) -> None:
    """
    What `run` checks for (SlotRules.shipped(), SLOT_RULES_TABLE and SLOT_RULES_PRIVATE) is what the file loads: the
    table's name, the set's elements, each chain's hook, priority and policy, and each rule, in the file's order.
    """
    tested = RulesFile(name)
    assert tested.table == runnerd.SLOT_RULES_TABLE
    shipped = SlotRules.shipped()[tested.family]
    assert sorted(tested.chains) == sorted(shipped)
    for chain, lines in tested.chains.items():
        assert lines[0] == f"type filter hook {chain} priority {shipped[chain].priority}; policy accept;"
        assert len(tested.rules(chain)) == len(shipped[chain].rules), chain
        for line, either in zip(tested.rules(chain), shipped[chain].rules):
            assert line in [rule.text for rule in either]
    if tested.family == "inet":
        assert tested.private() == runnerd.SLOT_RULES_PRIVATE
        assert all(len(either) == 1 for chain in shipped.values() for either in chain.rules)


def test_runnerd_takes_either_rule_between_slots() -> None:
    """The two bridge files hold the two rules that the check takes for the rule between slots, one each."""
    shipped = SlotRules.shipped()
    assert sorted(shipped) == ["bridge", "inet"]
    either = shipped["bridge"]["forward"].rules[0]
    assert [RulesFile(name).rules("forward") for name in RULES_FILES[1:]] == [[rule.text] for rule in either]


def test_the_loader_names_its_nft_and_its_rules() -> None:
    """The loader stops at the first failure, and loads from /etc/runnerd with the nft that `run` checks with."""
    script = (LINUX / "runnerd-slot-rules").read_text(encoding="utf-8")
    assert script.startswith("#!/bin/bash\n")
    assert "\nset -euo pipefail\n" in script
    assert f"nft=${{RUNNERD_NFT:-{runnerd.NFT}}}" in script
    assert "rules=${RUNNERD_RULES:-/etc/runnerd}" in script
    assert re.findall(r"\$rules/([\w.-]+)", script) == RULES_FILES


@needs_bash
def test_the_loader_loads_both_tables(loader: Loader) -> None:
    """The loader loads the inet table, then the rule between slots by the bridge's name, and no more."""
    finished, calls = loader.run()
    assert finished.returncode == 0, finished.stderr
    assert calls == ["-f /etc/runnerd/slots.nft", "-f /etc/runnerd/slots-bridge-name.nft"]


@needs_bash
def test_the_loader_falls_back_to_the_ports_names(loader: Loader) -> None:
    """Where the kernel refuses the rule by the bridge's name, the loader loads the one by the ports' names."""
    finished, calls = loader.run("slots-bridge-name.nft")
    assert finished.returncode == 0, finished.stderr
    assert calls == [
        "-f /etc/runnerd/slots.nft",
        "-f /etc/runnerd/slots-bridge-name.nft",
        "-f /etc/runnerd/slots-bridge-ports.nft",
    ]
    assert "loading the rule by the ports' names" in finished.stderr


@needs_bash
@pytest.mark.parametrize(
    "refuses, loaded",
    [
        (["slots.nft"], ["slots.nft"]),
        (
            ["slots-bridge-name.nft", "slots-bridge-ports.nft"],
            ["slots.nft", "slots-bridge-name.nft", "slots-bridge-ports.nft"],
        ),
    ],
)
def test_the_loader_fails_without_a_table(loader: Loader, refuses: List[str], loaded: List[str]) -> None:
    """
    When the inet table doesn't load, or neither rule between slots does, the loader fails, so that its unit fails,
    and neither multipassd nor runnerd.service, which require it, starts. It doesn't go on past the inet table.
    """
    finished, calls = loader.run(*refuses)
    assert finished.returncode != 0
    assert calls == [f"-f /etc/runnerd/{name}" for name in loaded]


def test_the_rules_load_before_multipass_starts() -> None:
    """
    The rules' unit is ordered before multipassd and wanted at boot; it is a oneshot that stays active once the loader
    has finished, so that multipassd starts only after the rules are loaded.
    """
    rules_unit = UnitFile(RULES_UNIT)
    assert MULTIPASSD in rules_unit.words("Unit", "Before")
    assert MULTIPASSD not in rules_unit.words("Unit", "After")
    assert rules_unit.values("Service", "Type") == ["oneshot"]
    assert rules_unit.values("Service", "RemainAfterExit") == ["yes"]
    assert rules_unit.values("Service", "ExecStart") == ["/usr/local/sbin/runnerd-slot-rules"]
    assert not rules_unit.values("Service", "ExecStop"), "stopping the unit must not unload the rules"
    assert rules_unit.words("Install", "WantedBy") == ["multi-user.target"]


def test_multipass_doesnt_start_without_the_rules() -> None:
    """
    Enabled, the rules' unit is required by multipassd: if the loader fails, multipassd doesn't start, and can't boot
    again a slot that was running when the host went down. With the unit's Before=, that is a start after the rules.
    """
    rules_unit = UnitFile(RULES_UNIT)
    assert rules_unit.words("Install", "RequiredBy") == [MULTIPASSD]
    assert MULTIPASSD in rules_unit.words("Unit", "Before")


def test_runnerd_starts_only_after_the_rules_and_multipass() -> None:
    """runnerd's unit requires the rules' unit and multipassd, and starts after both: if either fails, it doesn't."""
    runnerd_unit = UnitFile("runnerd.service")
    for other in (RULES_UNIT, MULTIPASSD):
        assert other in runnerd_unit.words("Unit", "Requires")
        assert other in runnerd_unit.words("Unit", "After")


def test_a_stop_drains_runnerd() -> None:
    """
    systemctl stop sends SIGTERM to runnerd's main process alone (KillMode=mixed), which drains it, and no timeout
    ends the drain: nothing in the unit kills runnerd, or its sessions, while a job runs.
    """
    runnerd_unit = UnitFile("runnerd.service")
    assert runnerd_unit.values("Service", "KillMode") == ["mixed"]
    assert runnerd_unit.values("Service", "KillSignal") in ([], ["SIGTERM"])
    assert runnerd_unit.values("Service", "TimeoutStopSec") == ["infinity"]
    for kills in ("TimeoutSec", "TimeoutAbortSec", "RuntimeMaxSec", "WatchdogSec", "ExecStop", "FinalKillSignal"):
        assert not runnerd_unit.values("Service", kills), kills


def test_runnerd_is_restarted_when_it_exits_1_not_when_it_drains() -> None:
    """Restart=on-failure starts runnerd again after exit 1; a drain's exit 0 is a success, and isn't restarted."""
    runnerd_unit = UnitFile("runnerd.service")
    assert runnerd_unit.values("Service", "Restart") == ["on-failure"]
    seconds = int(runnerd_unit.values("Service", "RestartSec")[0])
    assert seconds >= 10, "over systemd's start limit's interval, so the restarts never end"
    for changes_what_fails in ("SuccessExitStatus", "RestartPreventExitStatus", "RestartForceExitStatus"):
        assert not runnerd_unit.values("Service", changes_what_fails), changes_what_fails


def test_runnerd_runs_as_root_and_logs_to_the_journal() -> None:
    """runnerd's unit runs `run` with the host's config as root (no User=), without --log: its log is the journal's."""
    runnerd_unit = UnitFile("runnerd.service")
    assert runnerd_unit.values("Service", "ExecStart") == [
        "/usr/bin/python3 /root/runnerd/runnerd.py run --config /etc/runnerd/runnerd.json"
    ]
    assert not runnerd_unit.values("Service", "User") and not runnerd_unit.values("Service", "Group")
    assert "HOME=/root" in runnerd_unit.values("Service", "Environment"), "as build has it, in root's shell"
    assert runnerd_unit.values("Service", "Type") in ([], ["simple"])
    assert runnerd_unit.words("Install", "WantedBy") == ["multi-user.target"]


def test_the_readme_says_where_each_file_goes() -> None:
    """
    The README's table of what goes where on a Linux host names every file in linux/, and the paths in it are the
    ones the loader, the units and the example config use; the setup's commands install each file from the clone.
    """
    readme = Readme()
    where = readme.where()
    assert sorted(name for name in where if name.startswith("linux/")) == sorted(
        f"linux/{path.name}" for path in LINUX.iterdir()
    )
    for name in RULES_FILES:
        assert where[f"linux/{name}"] == f"/etc/runnerd/{name}", "where the loader reads it"
    assert UnitFile(RULES_UNIT).values("Service", "ExecStart") == [where["linux/runnerd-slot-rules"]]
    for name in (RULES_UNIT, "runnerd.service"):
        assert where[f"linux/{name}"] == f"/etc/systemd/system/{name}"
    command = UnitFile("runnerd.service").values("Service", "ExecStart")[0].split()
    assert command[1] == "/root/runnerd/runnerd.py" and "| `/root/runnerd/` |" in readme.table
    assert command[command.index("--config") + 1] == where["ec2.json"]
    example = json.loads((REPOSITORY / "ec2.json").read_text(encoding="utf-8"))
    assert example["token_command"][0] == "/usr/local/bin/ih-github"
    assert (
        "| | `/usr/local/bin/ih-github`, a link the `infrahouse-toolkit` package (2.75.0 or later) installs | |"
        in readme.table
    )
    assert "| | `/etc/runnerd/github-token`, while the config has `token_file` | 0600 |" in readme.table
    assert example["cloud_init"] == "/root/runnerd/base.yaml"
    # Run from the clone, where an upgrade's pull brings its new version: not installed.
    assert where[f"linux/{NAMES_CHECK}"] == f"/root/runnerd/linux/{NAMES_CHECK}"
    assert f"| `/root/runnerd/linux/{NAMES_CHECK}`, run from the clone | 0755 |" in readme.table
    assert f"\n   /root/runnerd/linux/{NAMES_CHECK}\n" in readme.setup
    for name in where:
        if name != f"linux/{NAMES_CHECK}":
            assert f" /root/runnerd/{name} " in readme.setup, f"the setup installs {name} from the clone"
    assert (
        "/usr/bin/install -m 0755 /root/runnerd/linux/runnerd-slot-rules /usr/local/sbin/runnerd-slot-rules\n"
        in readme.setup
    )


def test_the_setup_takes_no_job_before_its_checks() -> None:
    """
    In the README's setup the snap's refreshes are held, and runnerd's unit is enabled only after the rules' unit is
    (which is what makes multipassd require the rules), after the slots are built, and after the names check has
    shown that this Multipass names its bridge and ports as the rules expect.
    """
    setup = Readme().setup
    steps = [
        "/usr/bin/snap refresh --hold multipass\n",
        "/usr/bin/systemctl enable --now runnerd-slot-rules.service\n",
        "/usr/bin/python3 /root/runnerd/runnerd.py build --config /etc/runnerd/runnerd.json\n",
        f"   /root/runnerd/linux/{NAMES_CHECK}\n",
        "/usr/bin/systemctl enable --now runnerd.service\n",
    ]
    assert [setup.count(step) for step in steps] == [1, 1, 1, 1, 1]
    assert sorted(steps, key=setup.index) == steps
    assert "bridge link show |" not in setup, "a grep of the bridge's ports takes the stopped slots' for the probe's"


def test_the_names_check_goes_by_the_rules_names() -> None:
    """
    The names check passes on the names the rules go by, and on no others: a port named like the rules' tap-* on a
    bridge named like their mpqemubr*. It stops at the first command that fails, and names its probe VM as the README
    does.
    """
    script = (LINUX / NAMES_CHECK).read_text(encoding="utf-8")
    patterns = set()
    for name in RULES_FILES:
        for chain in RulesFile(name).chains.values():
            patterns.update(re.findall(r'"([^"]+)"', " ".join(chain)))
    assert set(re.findall(r"^    (\S+\*)\) ;;$", script, re.MULTILINE)) == patterns
    assert script.startswith("#!/bin/bash\n")
    assert "\nset -euo pipefail\n" in script
    assert "bridge=${RUNNERD_BRIDGE:-/usr/sbin/bridge}" in script
    assert "multipass=${RUNNERD_MULTIPASS:-/snap/bin/multipass}" in script
    assert '\nprobe=runnerd-names-$(printf \'%04x%04x\' "$RANDOM" "$RANDOM")\n' in script


@needs_bash
def test_the_names_check_can_run_from_the_clone() -> None:
    """The README runs the names check by its path in the clone: the file is executable there."""
    assert os.access(LINUX / NAMES_CHECK, os.X_OK)


@needs_bash
def test_the_names_check_finds_the_probes_port(names: NamesCheck) -> None:
    """
    After the setup's build, the bridge has the three stopped slots' ports, down. The check launches its VM, finds the
    one forwarding port that the launch added, says it is named as the rules expect, and deletes the VM.
    """
    check, calls = names.run(STOPPED_SLOTS, STOPPED_SLOTS + [PROBE])
    assert check.returncode == 0, check.stderr
    assert check.stdout.strip().endswith(
        "runnerd-names-<id>'s port is tap-0a1b2c3d4e5, on mpqemubrzone1: "
        "the names are those the slots' firewall rules expect"
    )
    assert calls == ["bridge link show", NamesCheck.LAUNCH, "bridge link show", NamesCheck.DELETE]


@needs_bash
def test_the_stopped_slots_ports_dont_pass_the_check(names: NamesCheck) -> None:
    """
    A launch that leaves the bridge as it was fails the check, though the stopped slots' ports there are named tap-...
    on mpqemubr...: a grep of `bridge link show` would have passed it. The probe's port is what must be there.
    """
    check, calls = names.run(STOPPED_SLOTS, STOPPED_SLOTS)
    assert check.returncode == 1
    assert "the launch of runnerd-names-<id> added 0 forwarding bridge ports, not 1: none" in check.stderr
    assert "Don't start runnerd" in check.stderr
    assert calls[-1] == NamesCheck.DELETE


@needs_bash
def test_a_port_that_forwarded_before_doesnt_count(names: NamesCheck) -> None:
    """A port that forwarded before the launch (a slot running, say) isn't the probe's: the new one is."""
    running = NamesCheck.port(4, "tap-4d3c2b1a0f9", "mpqemubrzone1", "forwarding")
    check, _ = names.run([running] + STOPPED_SLOTS, [running] + STOPPED_SLOTS + [PROBE])
    assert check.returncode == 0, check.stderr
    assert "port is tap-0a1b2c3d4e5, on mpqemubrzone1" in check.stdout


@needs_bash
def test_a_veths_name_is_read_without_its_peer(names: NamesCheck) -> None:
    """iproute2 prints a veth's name with its peer (tap-...@if2): the check reads the name before the @."""
    check, _ = names.run(
        STOPPED_SLOTS, STOPPED_SLOTS + [NamesCheck.port(9, "tap-0a1b2c3d4e5@if2", "mpqemubrzone1", "forwarding")]
    )
    assert check.returncode == 0, check.stderr
    assert "port is tap-0a1b2c3d4e5, on mpqemubrzone1" in check.stdout


@needs_bash
@pytest.mark.parametrize(
    "added, says",
    [
        (
            [NamesCheck.port(9, "vnet3", "mpqemubrzone1", "forwarding")],
            "runnerd-names-<id>'s port is vnet3, on mpqemubrzone1: not named tap-...",
        ),
        (
            [NamesCheck.port(9, "tap-0a1b2c3d4e5", "virbr0", "forwarding")],
            "runnerd-names-<id>'s port is tap-0a1b2c3d4e5, on virbr0: the bridge isn't named mpqemubr...",
        ),
        (
            [PROBE, NamesCheck.port(10, "tap-1b2c3d4e5f6", "mpqemubrzone2", "forwarding")],
            "added 2 forwarding bridge ports, not 1: "
            "tap-0a1b2c3d4e5 on mpqemubrzone1, tap-1b2c3d4e5f6 on mpqemubrzone2",
        ),
        (
            [NamesCheck.port(9, "tap-0a1b2c3d4e5", "mpqemubrzone1", "learning")],
            "added 0 forwarding bridge ports, not 1: none",
        ),
    ],
    ids=["another-port-name", "another-bridge-name", "two-new-ports", "a-port-that-doesnt-forward"],
)
def test_the_names_check_fails_on_anything_else(names: NamesCheck, added: List[str], says: str) -> None:
    """A port by another name, on a bridge by another name, two new ports, or none that forwards: exit 1, VM deleted."""
    check, calls = names.run(STOPPED_SLOTS, STOPPED_SLOTS + added)
    assert check.returncode == 1
    assert says in check.stderr
    assert calls == ["bridge link show", NamesCheck.LAUNCH, "bridge link show", NamesCheck.DELETE]


@needs_bash
def test_each_run_names_its_vm_afresh(names: NamesCheck) -> None:
    """
    Each run names its VM afresh (runnerd-names-<8 hex digits>), so that it can't take another VM, a check that runs
    beside it included, for its own; and it deletes the VM it launched, by that name.
    """
    seen = set()
    for _ in range(3):
        check, calls = names.run(STOPPED_SLOTS, STOPPED_SLOTS + [PROBE])
        assert check.returncode == 0, check.stderr
        assert calls[-1] == NamesCheck.DELETE
        seen.add(names.probe)
    assert len(seen) == 3


@needs_bash
@pytest.mark.parametrize("exits", [1, 2], ids=["launch-fails", "the-name-is-taken"])
def test_a_failed_launch_deletes_nothing(names: NamesCheck, exits: int) -> None:
    """
    A launch that fails checks nothing, and may have met a VM of the same name, or left its own half-made: the check
    deletes nothing it can't tell is its own. It fails, and names the VM for someone to look at.
    """
    check, calls = names.run(STOPPED_SLOTS, STOPPED_SLOTS + [PROBE], launch_exits=exits)
    assert check.returncode == 1
    assert "multipass launch runnerd-names-<id> failed (see above), so the names weren't checked" in check.stderr
    assert "if multipass list shows runnerd-names-<id>, look at it" in check.stderr
    assert calls == ["bridge link show", NamesCheck.LAUNCH]


@needs_bash
def test_a_bridge_that_fails_fails_the_names_check(names: NamesCheck) -> None:
    """When `bridge link show` fails, the check fails before it launches anything, and deletes nothing."""
    (names.directory / "bridge").write_text("#!/bin/bash\necho 'bridge: cannot open netlink socket' >&2\nexit 1\n")
    check, calls = names.run(STOPPED_SLOTS, STOPPED_SLOTS + [PROBE])
    assert check.returncode != 0
    assert not [call for call in calls if call.startswith("multipass")]
    assert "runnerd-names" not in check.stderr


@needs_bash
def test_a_failed_delete_fails_the_names_check(names: NamesCheck) -> None:
    """
    When the VM it launched can't be deleted, the check fails, though the names were right, and names the VM it left:
    an image must not be made with it, nor the host serve jobs beside it.
    """
    check, calls = names.run(STOPPED_SLOTS, STOPPED_SLOTS + [PROBE], delete_exits=1)
    assert check.returncode == 1
    assert "the names are those the slots' firewall rules expect" in check.stdout
    assert "multipass delete --purge runnerd-names-<id> failed (see above): the VM is left" in check.stderr
    assert calls == ["bridge link show", NamesCheck.LAUNCH, "bridge link show", NamesCheck.DELETE]


@needs_bash
def test_a_failed_delete_after_a_failed_check(names: NamesCheck) -> None:
    """A check that fails, and then can't delete its VM, says both, and fails."""
    check, _ = names.run(STOPPED_SLOTS, STOPPED_SLOTS, delete_exits=1)
    assert check.returncode == 1
    assert "added 0 forwarding bridge ports, not 1: none" in check.stderr
    assert "multipass delete --purge runnerd-names-<id> failed (see above): the VM is left" in check.stderr


@pytest.mark.skipif(not RealNft.can_check(), reason="needs Linux, root and nft")
@pytest.mark.parametrize("name", RULES_FILES)
def test_nft_accepts_the_rules(name: str) -> None:
    """
    A real nft, and the kernel under it, accept each rules file (nft -c -f loads nothing). A kernel without the bridge
    family (WSL's, say) can't say anything of the bridge tables: skipped there.
    """
    tested = RulesFile(name)
    checked = subprocess.run(
        [runnerd.NFT, "-c", "-f", str(tested.path)], capture_output=True, text=True, timeout=60, check=False
    )
    if tested.family == "bridge" and re.search(
        r":1-\d+: Error: Could not process rule: Operation not supported\ntable bridge runnerd_slots\n", checked.stderr
    ):
        pytest.skip("this kernel has no bridge family for nftables")
    assert checked.returncode == 0, checked.stderr
