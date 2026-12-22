"""
Tests for runner_prefix: the names it gives a host's runners, apart from its slots' names, and whose leftovers they
are. Hosts booted from one image share their slots' names, and mustn't take each other's runners for their own.
"""

import logging
import re
import threading
from typing import Callable, List, Tuple

import pytest
from test_leftovers import FakeGitHub, listed

from runnerd import Config, LeftoverRunners, Multipass, Slot, destroy, status

# Two hosts from one image: one host in both configs, and each instance's ID as its runner_prefix.
OURS = "i-0123456789abcdef0"
THEIRS = "i-0fedcba9876543210"


class RegisteringGitHub:
    """The GitHub methods a slot calls for a runner that never starts: it keeps the name the slot registered."""

    def __init__(self) -> None:
        self.names: List[str] = []

    def jit_config(self, name: str) -> Tuple[int, str]:
        """
        :param name: the runner's name, which names records.
        :return: its ID and its JIT configuration.
        """
        self.names.append(name)
        return len(self.names), "encoded-jit-config"

    def delete(self, _runner_id: int) -> bool:
        """
        :return: True: GitHub deleted the runner.
        """
        return True


def registered_names(config: Config) -> List[str]:
    """
    Has each of a host's slots register a runner, while the host drains: the runner never starts.

    :param config: the host's config.
    :return: the runners' names, in the slots' order.
    """
    github = RegisteringGitHub()
    draining = threading.Event()
    draining.set()
    for slot in config.slot_names():
        Slot(slot, config, Multipass("multipass"), github, draining).serve_one_job()
    return github.names


@pytest.fixture(name="ours")
def fixture_ours(config_path: Callable[..., str]) -> Config:
    """This host: slots mac-1 and mac-2, runners under OURS."""
    return Config(config_path(runner_prefix=OURS))


@pytest.mark.parametrize("settings, prefix", [({}, "mac"), ({"runner_prefix": OURS}, OURS)])
def test_runners_name(config_path: Callable[..., str], settings: dict, prefix: str) -> None:
    """A runner is <runner_prefix>-<n>-<8 hex>, <n> its slot's number; without runner_prefix, <host>-<n>-<8 hex>."""
    names = registered_names(Config(config_path(slots=11, **settings)))
    assert len(names) == 11
    for number, name in enumerate(names, 1):
        assert re.fullmatch(f"{prefix}-{number}-[0-9a-f]{{8}}", name)


def test_runner_of_a_host_whose_name_ends_like_a_slots(config_path: Callable[..., str]) -> None:
    """<n> is the slot's number, whatever dashes and digits host has: build-7-1's runner is <runner_prefix>-1-..."""
    names = registered_names(Config(config_path(host="build-7", runner_prefix=OURS)))
    assert [name[:-9] for name in names] == [f"{OURS}-1", f"{OURS}-2"]


@pytest.mark.parametrize("state", ["offline", "online"])
@pytest.mark.parametrize("busy", [False, True])
def test_hosts_of_one_image_leave_each_others_runners(
    config_path: Callable[..., str], caplog: pytest.LogCaptureFixture, state: str, busy: bool
) -> None:
    """
    Two hosts with one host and a runner_prefix each: neither's runners, idle or busy, online or offline, are the
    other's leftovers. They are never listed as such, removed, or waited for: the first listing ends the removal.
    """
    caplog.set_level(logging.INFO, logger="runnerd")
    for own, other in ((OURS, THEIRS), (THEIRS, OURS)):
        others = registered_names(Config(config_path(runner_prefix=other)))
        github = FakeGitHub([listed(number, name, state, busy) for number, name in enumerate(others, 1)])
        assert LeftoverRunners(Config(config_path(runner_prefix=own)), github).remove() is True
        assert github.events == ["list"]
    assert "leftover" not in caplog.text


def test_runners_under_host_arent_leftovers_of_a_host_with_a_prefix(ours: Config) -> None:
    """With a runner_prefix, a runner named by host is another host's: one from the same image without the key, say."""
    github = FakeGitHub([listed(1, "mac-1-0123abcd"), listed(2, "mac-2-89abcdef", "online", busy=True)])
    assert LeftoverRunners(ours, github).remove() is True
    assert github.events == ["list"]


def test_runners_under_a_prefix_arent_leftovers_of_a_host_without_one(config_path: Callable[..., str]) -> None:
    """Without a runner_prefix, only the runners named by host are leftovers, as before the key."""
    github = FakeGitHub([listed(1, f"{OURS}-1-0123abcd"), listed(2, "mac-1-0123abcd")])
    assert LeftoverRunners(Config(config_path()), github).remove() is True
    assert github.deletes() == [2]


def test_own_leftovers_go_by_their_slot(ours: Config, caplog: pytest.LogCaptureFixture) -> None:
    """
    This host's leftovers under its prefix: an idle one goes at once, a busy one once its slot is restored. The slot is
    <host>-<n>, from the runner's <n>: that is the name the slot reports, and the log gives.
    """
    caplog.set_level(logging.INFO, logger="runnerd")
    idle = listed(1, f"{OURS}-1-89abcdef", "online")
    github = FakeGitHub(
        [idle] + [listed(number, f"{OURS}-{number}-0123abcd", "online", busy=True) for number in (2, 3)]
    )
    github.busy_answers.update({2: True, 3: True})
    leftovers = LeftoverRunners(ours, github)
    for restored, deleted in ((None, [1]), ("mac-1", [1]), ("mac-3", [1, 3]), ("mac-2", [1, 3, 2])):
        if restored:
            leftovers.restored(restored)
        assert leftovers.remove() is (len(deleted) == 3)
        assert github.deletes() == deleted, f"after {restored}'s restore"
    assert f"leftover runner {OURS}-2-0123abcd (runner 2) is online and busy: removing it once mac-2 is" in caplog.text


def test_own_busy_leftover_goes_once_github_reports_it_idle(ours: Config) -> None:
    """A busy leftover under the prefix goes once GitHub no longer reports it busy, its slot restored or not."""
    github = FakeGitHub([listed(1, f"{OURS}-1-0123abcd", "online", busy=True)])
    github.busy_answers[1] = [True, False]
    leftovers = LeftoverRunners(ours, github)
    assert leftovers.remove() is False
    assert leftovers.remove() is False
    assert leftovers.remove() is True
    assert github.deletes() == [1]


@pytest.mark.parametrize(
    "own, other",
    [
        ("i-0abc", "i-0abc1"),
        ("i-0abc", "i-0abc-1"),
        ("i-0abc", "i-0abc-1-2"),
        ("i-0abc", "i-0abc-1-01234567"),
        ("i-0abc", "i-0abc-"),
        ("1", "1-1"),
        ("i.0abc", "i-0abc"),
        ("mac", "Mac"),
    ],
)
def test_no_prefix_matches_anothers_runners(config_path: Callable[..., str], own: str, other: str) -> None:
    """
    A prefix that begins another, or another that ends with what looks like a slot's number, or like a number and 8 hex
    digits: neither host takes the other's runners for its leftovers, and each still takes its own. The 8 hex digits
    may all be digits, and the slots' numbers have one digit or more.
    """

    def names(prefix: str) -> List[str]:
        generated = registered_names(Config(config_path(slots=12, runner_prefix=prefix)))
        return generated + [f"{prefix}-{number}-01234567" for number in range(1, 13)]

    ids = {name: number for number, name in enumerate(names(own) + names(other), 1)}
    assert len(ids) == 48
    for prefix in (own, other):
        github = FakeGitHub([listed(number, name) for name, number in ids.items()])
        assert LeftoverRunners(Config(config_path(runner_prefix=prefix)), github).remove() is True
        expected = range(1, 25) if prefix == own else range(25, 49)
        assert github.deletes() == list(expected)


def test_status_and_destroy_go_by_the_slots(cli, ours: Config, capsys: pytest.CaptureFixture) -> None:
    """status and destroy name the slots by host, whatever the runners' prefix."""
    cli.instances = {"mac-1": "Running", f"{OURS}-1": "Running"}
    assert status(ours, Multipass("multipass")) == 0
    shown = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert shown == [["mac-1", "Running"], ["mac-2", "absent"]]
    assert destroy(ours, Multipass("multipass")) == 0
    assert {call[-1] for call in cli.commands("delete")} == {"mac-1"}
    assert cli.instances == {f"{OURS}-1": "Running"}
