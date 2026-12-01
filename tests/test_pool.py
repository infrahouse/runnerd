"""Tests for Pool: draining on the first signal, stopping at once on the second, and a slot that crashes."""

import os
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Callable, Iterator, List

import pytest

import runnerd
from runnerd import GitHubError, Pool


class FakeSlot(threading.Thread):
    """
    A slot's thread, busy with its VM until told to finish (finish), or until draining when it drains promptly.
    Records the Pool's calls to it.
    """

    def __init__(self, name: str, draining: threading.Event, drains_promptly: bool = True, crash: str = ""):
        """
        :param crash: "at once" to crash as it starts, "draining" once draining begins; "" never to.
        """
        super().__init__(name=name, daemon=True)
        self.slot = name
        self.draining = draining
        self.drains_promptly = drains_promptly
        self.crash = crash
        self.finish = threading.Event()
        self.calls: list = []
        self.ended_cleanly = False

    def run(self) -> None:
        """Waits like a slot: until draining (if it drains promptly) or until finish; or crashes at once."""
        if self.crash == "at once":
            raise KeyError("runner")
        while not self.finish.is_set():
            if self.crash == "draining" and self.draining.is_set():
                raise KeyError("runner")
            if self.drains_promptly and self.draining.is_set():
                break
            self.finish.wait(0.01)
        self.ended_cleanly = True

    def release_if_idle(self) -> None:
        """Records the release."""
        self.calls.append("release_if_idle")

    def kill(self) -> None:
        """Records the kill."""
        self.calls.append("kill")


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch):
    """The Pool checks its slots every 10 ms instead of every second or 30."""
    monkeypatch.setattr(runnerd, "POWER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runnerd, "SLOT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runnerd, "DRAIN_POLL_SECONDS", 0.01)


@pytest.fixture(name="pools")
def fixture_pools() -> Iterator[List[Pool]]:
    """
    Closes the Pools a test appends here when it ends.

    :return: the list to append to.
    """
    made: List[Pool] = []
    yield made
    for pool in made:
        for slot in pool.slots:
            slot.finish.set()
        pool.close()


@pytest.fixture(name="make_pool")
def fixture_make_pool(pools) -> Callable[..., tuple]:
    """
    :return: a function that makes a Pool on AC power, with one FakeSlot per dict of options, and starts its serve()
        in a thread; it returns the Pool, the thread, and a dict that gets serve()'s result.
    """

    def make(*slot_options: dict, require_ac_power: bool = False) -> tuple:
        draining = threading.Event()
        slots = [FakeSlot(f"mac-{number}", draining, **options) for number, options in enumerate(slot_options, 1)]
        pool = Pool(SimpleNamespace(require_ac_power=require_ac_power), slots, draining)
        pools.append(pool)
        result: dict = {}
        serving = threading.Thread(target=lambda: result.update(code=pool.serve()), daemon=True)
        serving.start()
        time.sleep(0.05)
        return pool, serving, result

    return make


def test_first_signal_drains_and_waits_for_the_slots(make_pool):
    """The first signal drains: idle runners are released, and serve() returns 0 once every slot has stopped."""
    pool, serving, result = make_pool({}, {"drains_promptly": False})
    pool.on_signal(signal.SIGTERM, None)
    time.sleep(0.1)
    assert pool.draining.is_set()
    assert serving.is_alive(), "a slot still finishing its job keeps serve() waiting"
    assert all(slot.calls == ["release_if_idle"] for slot in pool.slots)
    pool.slots[1].finish.set()
    serving.join(timeout=5)
    assert result == {"code": 0}


def test_second_signal_stops_without_waiting_for_busy_slots(make_pool):
    """The second signal ends every runner and returns at once, even with slots still busy with their VMs."""
    pool, serving, result = make_pool({"drains_promptly": False}, {"drains_promptly": False})
    pool.on_signal(signal.SIGINT, None)
    time.sleep(0.1)
    pool.on_signal(signal.SIGINT, None)
    serving.join(timeout=5)
    assert not serving.is_alive()
    assert result == {"code": 0}
    assert all(slot.calls == ["release_if_idle", "kill"] for slot in pool.slots)
    assert all(slot.is_alive() for slot in pool.slots), "the slots were still busy: serve() didn't wait for them"
    for slot in pool.slots:
        slot.finish.set()


@pytest.mark.parametrize(
    "slot_options",
    [
        [{"crash": "at once"}, {}],
        [{"crash": "at once"}],
        [{"crash": "at once"}, {"crash": "at once"}],
    ],
)
def test_a_crashed_slot_drains_the_rest_and_exits_1(monkeypatch, make_pool, slot_options):
    """
    A slot whose thread ends on an unexpected error makes the Pool drain and return 1, to be restarted: also when it
    was the only slot, or every slot crashed, before serve() first looked.
    """
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    pool, serving, result = make_pool(*slot_options)
    serving.join(timeout=5)
    assert result == {"code": 1}
    assert pool.crashed() == [slot.slot for slot in pool.slots if slot.crash]


def test_a_slot_that_crashes_while_draining_exits_1(monkeypatch, make_pool):
    """A slot that crashes after draining began (stopping its VM, say) still makes serve() return 1."""
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    pool, serving, result = make_pool({"crash": "draining"}, {})
    pool.on_signal(signal.SIGTERM, None)
    serving.join(timeout=5)
    assert result == {"code": 1}


def test_release_idle_goes_on_past_a_github_error(pools):
    """A slot whose runner can't be released is logged; the other slots' runners are still released."""
    draining = threading.Event()
    failing, other = FakeSlot("mac-1", draining), FakeSlot("mac-2", draining)

    def github_fails():
        raise GitHubError("no network")

    failing.release_if_idle = github_fails
    pool = Pool(SimpleNamespace(require_ac_power=False), [failing, other], draining)
    pools.append(pool)
    pool.release_idle()
    assert other.calls == ["release_if_idle"]


def test_two_signals_during_the_quiet_wait_stop_at_once(monkeypatch, make_pool):
    """
    Two signals while serve() waits out its 30 s between power checks stop it at once: it doesn't finish the wait.
    """
    monkeypatch.setattr(runnerd, "SLOT_POLL_SECONDS", 30)
    pool, serving, result = make_pool({"drains_promptly": False})
    began = time.monotonic()
    pool.on_signal(signal.SIGTERM, None)
    pool.on_signal(signal.SIGTERM, None)
    serving.join(timeout=5)
    assert result == {"code": 0}
    assert time.monotonic() - began < 1
    assert pool.draining.is_set()
    assert "kill" in pool.slots[0].calls


def test_releasing_on_battery_doesnt_hold_up_a_stop(monkeypatch, make_pool):
    """GitHub calls that release idle runners on battery don't keep serve() from acting on a second signal."""
    monkeypatch.setattr(runnerd, "SLOT_POLL_SECONDS", 30)
    monkeypatch.setattr(runnerd, "on_ac_power", lambda: False)
    github_answers = threading.Event()
    monkeypatch.setattr(FakeSlot, "release_if_idle", lambda slot: github_answers.wait(30))
    pool, serving, result = make_pool({"drains_promptly": False}, require_ac_power=True)
    began = time.monotonic()
    pool.on_signal(signal.SIGTERM, None)
    pool.on_signal(signal.SIGTERM, None)
    serving.join(timeout=5)
    github_answers.set()
    assert result == {"code": 0}
    assert time.monotonic() - began < 1


def test_a_slow_power_query_doesnt_hold_up_a_stop(monkeypatch, make_pool):
    """A pmset that doesn't answer keeps neither serve() from acting on a second signal, nor the slots from serving."""
    monkeypatch.setattr(runnerd, "SLOT_POLL_SECONDS", 30)
    asked, answered = threading.Event(), threading.Event()

    def slow_pmset() -> bool:
        asked.set()
        answered.wait(30)
        return True

    monkeypatch.setattr(runnerd, "on_ac_power", slow_pmset)
    pool, serving, result = make_pool({"drains_promptly": False}, require_ac_power=True)
    assert asked.wait(5), "the power query is under way"
    began = time.monotonic()
    pool.on_signal(signal.SIGTERM, None)
    pool.on_signal(signal.SIGTERM, None)
    serving.join(timeout=5)
    answered.set()
    assert result == {"code": 0}
    assert time.monotonic() - began < 1


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("pmset", 30), FileNotFoundError("pmset")])
def test_power_query_that_fails_is_ac(monkeypatch, caplog, failure):
    """A pmset that times out or can't run is taken for AC power, logged: nothing is released on a guess."""

    def fail(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(runnerd.sys, "platform", "darwin")
    monkeypatch.setattr(runnerd.subprocess, "run", fail)
    assert runnerd.on_ac_power() is True
    assert "taking it for AC power" in caplog.text


def raise_in_this_thread(signum: int) -> None:
    """
    Raises the signal in the calling thread. Python's C handler then runs there, not in the main thread, so serve()
    wakes only through the wakeup fd; and on Windows it calls the handler, where os.kill() would end the process.

    :param signum: the signal.
    """
    signal.raise_signal(signum)


def kill_this_process(signum: int) -> None:
    """
    Sends the signal to this process, as launchd and kill(1) do. POSIX only: on Windows, os.kill() ends the process.

    :param signum: the signal.
    """
    os.kill(os.getpid(), signum)


@pytest.mark.parametrize(
    "send",
    [
        raise_in_this_thread,
        pytest.param(
            kill_this_process,
            marks=pytest.mark.skipif(sys.platform == "win32", reason="os.kill() ends the process on Windows"),
        ),
    ],
)
def test_real_signals_wake_serve(monkeypatch, pools, send):
    """Two real SIGTERMs, from another thread while serve() waits in the main thread, stop it at once."""
    monkeypatch.setattr(runnerd, "SLOT_POLL_SECONDS", 30)
    draining = threading.Event()
    slot = FakeSlot("mac-1", draining, drains_promptly=False)
    pool = Pool(SimpleNamespace(require_ac_power=False), [slot], draining)
    pools.append(pool)
    handlers = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)

    def send_two():
        time.sleep(0.2)
        send(signal.SIGTERM)
        time.sleep(0.2)
        send(signal.SIGTERM)

    sender = threading.Thread(target=send_two)
    pool.install_signal_handlers()
    try:
        began = time.monotonic()
        sender.start()
        assert pool.serve() == 0
        assert time.monotonic() - began < 2
    finally:
        sender.join()
        pool.close()
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == handlers
    assert draining.is_set()
    assert slot.calls == ["release_if_idle", "kill"]
