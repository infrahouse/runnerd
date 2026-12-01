"""
Tests for LeftoverRunners: this host's runners from an earlier run are removed, the busy ones once their slot has been
restored, and none that this run registered.
"""

import io
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace
from typing import Dict, Iterator, List, Optional

import pytest

import runnerd
from runnerd import Config, GitHub, GitHubError, LeftoverRunners, Multipass, Slot


def listed(runner_id: int, name: str, status: str = "offline", busy: bool = False) -> dict:
    """
    A runner as GitHub lists it.

    :param runner_id: its ID.
    :param name: its name.
    :param status: online or offline.
    :param busy: whether it's running a job.
    :return: the runner, as GitHub's list of runners has it.
    """
    return {"id": runner_id, "name": name, "status": status, "busy": busy, "labels": []}


class FakeGitHub:
    """
    The GitHub methods LeftoverRunners calls, on a list of runners. events records the calls.

    A listing raises the exceptions in list_failures first, one per listing; then it gives the next list in listings,
    if any is left, as GitHub's pages can when runners come and go between them, and the runners in listing after
    that. busy() answers from busy_answers by runner ID (False when it has none; a list is answered in order).
    delete() raises a GitHubError for a runner in refusals as many times as given there (GitHub refusing a runner it
    reports busy). Otherwise it takes the runner out of listing, unless keep_listed (GitHub listing it a little longer),
    and is False for one in gone.
    """

    def __init__(self, runners: List[dict]) -> None:
        self.listing = list(runners)
        self.listings: List[List[dict]] = []
        self.keep_listed = False
        self.registered: set = set()
        self.list_failures: List[Exception] = []
        self.busy_answers: Dict[int, object] = {}
        self.refusals: Dict[int, int] = {}
        self.gone: set = set()
        self.events: list = []

    def runners(self) -> Iterator[dict]:
        """The organization's runners, or the next failure in list_failures."""
        self.events.append("list")
        if self.list_failures:
            raise self.list_failures.pop(0)
        yield from list(self.listings.pop(0) if self.listings else self.listing)

    def busy(self, runner_id: int) -> Optional[bool]:
        """Records the question, and answers from busy_answers."""
        self.events.append(("busy?", runner_id))
        answer = self.busy_answers.get(runner_id, False)
        if isinstance(answer, list):
            return answer.pop(0)
        return answer

    def delete(self, runner_id: int) -> bool:
        """Records the delete; refuses it as refusals says; False for a runner in gone."""
        self.events.append(("delete", runner_id))
        if self.refusals.get(runner_id):
            self.refusals[runner_id] -= 1
            raise GitHubError(f"GitHub DELETE /orgs/example/actions/runners/{runner_id}: 422 runner is busy")
        if not self.keep_listed:
            self.listing = [runner for runner in self.listing if runner["id"] != runner_id]
        return runner_id not in self.gone

    def deletes(self) -> List[int]:
        """
        :return: the runners deleted, or asked to be, in order.
        """
        return [event[1] for event in self.events if event[0] == "delete"]


@pytest.fixture(name="config")
def fixture_config(config_path) -> Config:
    """Host mac, slots mac-1 and mac-2."""
    return Config(config_path())


def test_leftovers_github_doesnt_report_busy_are_removed_at_once(config):
    """
    Leftovers GitHub doesn't report busy are removed at once, online or offline: an online one could take a job that
    its slot's restore would end. Runners of other hosts, and names runnerd doesn't give, are left alone.
    """
    github = FakeGitHub(
        [
            listed(1, "mac-1-0123abcd", "offline"),
            listed(2, "mac-2-89abcdef", "online"),
            listed(3, "windows-1-0123abcd", "offline"),
            listed(4, "mac-1", "offline"),
            listed(5, "mac-1-0123abcd-x", "offline"),
            listed(6, "build-mac-1-0123abcd", "offline"),
        ]
    )
    assert LeftoverRunners(config, github).remove() is True
    assert github.deletes() == [1, 2]
    assert ("busy?", 1) not in github.events, "the listing already said"


def test_busy_leftover_is_removed_once_its_slot_is_restored(config, caplog):
    """A busy leftover isn't removed before its slot is restored, which ends it; then it is, whatever GitHub says."""
    caplog.set_level(logging.INFO, logger="runnerd")
    github = FakeGitHub([listed(1, "mac-1-0123abcd", "online", busy=True), listed(2, "mac-2-89abcdef", "online")])
    github.busy_answers[1] = True
    leftovers = LeftoverRunners(config, github)
    assert leftovers.remove() is False
    assert github.deletes() == [2]
    assert "removing it once mac-1 is restored" in caplog.text
    leftovers.restored("mac-2")
    assert leftovers.remove() is False
    assert github.deletes() == [2], "mac-2's restore says nothing about mac-1"
    leftovers.restored("mac-1")
    assert leftovers.remove() is True
    assert github.deletes() == [2, 1]
    assert github.events.count("list") == 2, "once to find them, and once more to find none left"


def test_busy_leftover_that_finishes_its_job_is_removed(config):
    """A leftover that was busy is removed as soon as GitHub no longer reports it busy, restored or not."""
    github = FakeGitHub([listed(1, "mac-1-0123abcd", "online", busy=True)])
    github.busy_answers[1] = [True, False]
    leftovers = LeftoverRunners(config, github)
    assert leftovers.remove() is False
    assert leftovers.remove() is False
    assert leftovers.remove() is True
    assert github.deletes() == [1]


def test_refused_deletion_is_retried(config, caplog):
    """
    GitHub refuses to remove a runner it still reports busy, also once its slot has been restored. The refusal is
    logged, and doesn't end the round: the runner is removed in a later one, and the other leftovers in this one.
    """
    github = FakeGitHub([listed(1, "mac-1-0123abcd", "online", busy=True), listed(2, "mac-2-89abcdef", "offline")])
    github.refusals[1] = 2
    leftovers = LeftoverRunners(config, github)
    leftovers.restored("mac-1")
    assert leftovers.remove() is False
    assert github.deletes() == [1, 2]
    assert "could not remove leftover runner mac-1-0123abcd (runner 1)" in caplog.text
    assert "422 runner is busy" in caplog.text
    assert leftovers.remove() is False
    assert leftovers.remove() is True
    assert github.deletes() == [1, 2, 1, 1]


def test_leftover_github_no_longer_knows_is_done(config):
    """A leftover GitHub answers 404 for, to the question or to the delete, is gone: it's not asked about again."""
    github = FakeGitHub([listed(1, "mac-1-0123abcd", busy=True), listed(2, "mac-2-89abcdef")])
    github.busy_answers[1] = None
    github.gone.add(2)
    leftovers = LeftoverRunners(config, github)
    assert leftovers.remove() is False
    assert leftovers.remove() is True
    assert github.deletes() == [2]
    assert github.events.count(("busy?", 1)) == 1


def test_leftover_of_a_slot_this_run_doesnt_serve(config):
    """
    A leftover of a slot that isn't in the config any more (slots went from 3 to 2, say) is never restored by this run:
    it's removed once GitHub no longer reports it busy.
    """
    github = FakeGitHub([listed(1, "mac-3-0123abcd", "online", busy=True)])
    github.busy_answers[1] = [True, False]
    leftovers = LeftoverRunners(config, github)
    leftovers.restored("mac-1")
    leftovers.restored("mac-2")
    assert leftovers.remove() is False
    assert leftovers.remove() is False
    assert leftovers.remove() is True
    assert github.deletes() == [1]


def test_leftover_a_listing_missed_is_removed(config):
    """
    A leftover the first listing misses (other runners deleted while GitHub paged through the list, say) is removed
    once a later listing names it: the removal ends only when a listing finds no leftover.
    """
    missed = listed(2, "mac-2-89abcdef")
    github = FakeGitHub([listed(1, "mac-1-0123abcd"), missed])
    github.listings.append([listed(1, "mac-1-0123abcd")])
    assert LeftoverRunners(config, github).remove() is True
    assert github.deletes() == [1, 2]
    assert github.events.count("list") == 3


def test_removed_leftover_github_still_lists_isnt_removed_again(config):
    """A leftover GitHub still lists right after its delete, or after a 404, isn't taken for a new leftover."""
    github = FakeGitHub([listed(1, "mac-1-0123abcd"), listed(2, "mac-2-89abcdef")])
    github.keep_listed = True
    github.gone.add(2)
    assert LeftoverRunners(config, github).remove() is True
    assert github.deletes() == [1, 2]
    assert github.events.count("list") == 2


def test_github_unreachable_at_startup(config, caplog):
    """
    When GitHub can't list the runners, the listing is tried again. By then the slots may have registered runners of
    their own, with names that look like leftovers: those are left alone.
    """
    github = FakeGitHub([listed(1, "mac-1-0123abcd"), listed(2, "mac-1-89abcdef", "online", busy=True)])
    github.list_failures.append(GitHubError("GitHub GET /orgs/example/actions/runners: no route to host"))
    leftovers = LeftoverRunners(config, github)
    assert leftovers.remove() is False
    assert "could not list leftover runners" in caplog.text
    assert not github.deletes()
    github.registered.add("mac-1-89abcdef")
    leftovers.restored("mac-1")
    assert leftovers.remove() is True
    assert github.deletes() == [1]


def test_watch_wakes_when_a_slot_is_restored(config, monkeypatch):
    """
    watch() tries again every RETRY_SECONDS, and at once when a slot is restored; it ends once no leftover is left.
    """
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 30)
    github = FakeGitHub([listed(1, "mac-1-0123abcd", "online", busy=True)])
    github.busy_answers[1] = True
    leftovers = LeftoverRunners(config, github)
    watching = threading.Thread(target=leftovers.watch, args=(threading.Event(),), daemon=True)
    watching.start()
    time.sleep(0.1)
    assert watching.is_alive()
    began = time.monotonic()
    leftovers.restored("mac-1")
    watching.join(5)
    assert not watching.is_alive()
    assert time.monotonic() - began < 1
    assert github.deletes() == [1]


def test_watch_ends_when_draining(config, monkeypatch):
    """watch() ends with the run's drain, even with leftovers left: the next start looks for them again."""
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 0.01)
    github = FakeGitHub([])
    github.list_failures = [GitHubError("no route to host")] * 1000
    draining = threading.Event()
    watching = threading.Thread(target=LeftoverRunners(config, github).watch, args=(draining,), daemon=True)
    watching.start()
    time.sleep(0.1)
    draining.set()
    watching.join(5)
    assert not watching.is_alive()


def test_watch_survives_github_errors(config, monkeypatch):
    """GitHub failing to list, or to remove, doesn't end watch(): it tries again until every leftover is removed."""
    monkeypatch.setattr(runnerd, "RETRY_SECONDS", 0.01)
    github = FakeGitHub([listed(1, "mac-1-0123abcd")])
    github.list_failures.append(GitHubError("no route to host"))
    github.refusals[1] = 1
    LeftoverRunners(config, github).watch(threading.Event())
    assert github.deletes() == [1, 1]


@pytest.mark.parametrize(
    "reset, instances, expected",
    [
        ("snapshot", {"mac-1": "Running"}, ["stop", "restore"]),
        ("relaunch", {"mac-1": "Running"}, ["delete"]),
    ],
)
def test_reset_tells_the_leftovers_once_the_slot_is_restored(cli, config_path, reset, instances, expected):
    """The slot's reset tells the leftovers once nothing from before runs in it: after the restore, or the delete."""
    cli.instances = dict(instances)
    config = Config(config_path(reset=reset))
    calls = []
    # Stands in for LeftoverRunners: records, for each restored(), the multipass commands run until then.
    recorder = SimpleNamespace(
        restored=lambda slot: calls.append((slot, [call[0] for call in cli.calls if call[0] != "list"]))
    )
    slot = Slot("mac-1", config, Multipass("multipass"), None, threading.Event(), recorder)
    slot.reset()
    assert calls == [("mac-1", expected)]


def test_reset_without_leftovers(cli, config_path):
    """A slot made without leftovers to tell (as the other tests make them) resets as before."""
    cli.instances = {"mac-1": "Stopped"}
    Slot("mac-1", Config(config_path()), Multipass("multipass"), None, threading.Event()).reset()
    assert cli.commands("restore") == [["restore", "mac-1.clean", "--destructive"]]


def test_jit_config_records_the_name_before_github_registers_it(config, monkeypatch):
    """
    A runner's name is in GitHub.registered before GitHub registers it: a listing GitHub answers meanwhile may name it
    already, and LeftoverRunners mustn't take it for a leftover.
    """
    github = GitHub(config)
    seen = []

    def register(request: urllib.request.Request, **_kwargs) -> io.BytesIO:
        seen.append(json.loads(request.data)["name"] in github.registered)
        response = io.BytesIO(json.dumps({"runner": {"id": 7}, "encoded_jit_config": "jit"}).encode())
        response.status = 201
        return response

    monkeypatch.setattr(runnerd.urllib.request, "urlopen", register)
    assert github.jit_config("mac-1-0123abcd") == (7, "jit")
    assert seen == [True]
    assert github.registered == {"mac-1-0123abcd"}


def test_jit_config_that_fails_keeps_the_name(config, monkeypatch):
    """A registration that fails keeps its name in registered: GitHub may have registered it all the same."""

    def fail(request: urllib.request.Request, **_kwargs) -> io.BytesIO:
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(runnerd.urllib.request, "urlopen", fail)
    github = GitHub(config)
    with pytest.raises(GitHubError):
        github.jit_config("mac-1-0123abcd")
    assert "mac-1-0123abcd" in github.registered
