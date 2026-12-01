"""Tests for Pool: draining on the first signal, stopping at once on the second, and a slot that crashes."""

import signal
import threading
import time
from types import SimpleNamespace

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
    monkeypatch.setattr(runnerd, "DRAIN_POLL_SECONDS", 0.01)


def make_pool(*slot_options: dict):
    """
    A Pool on AC power, with one FakeSlot per dict of options.

    :return: the Pool, and its serve() running in a thread whose result goes into the returned dict.
    """
    draining = threading.Event()
    slots = [FakeSlot(f"mac-{number}", draining, **options) for number, options in enumerate(slot_options, 1)]
    pool = Pool(SimpleNamespace(require_ac_power=False), slots, draining)
    result: dict = {}
    serving = threading.Thread(target=lambda: result.update(code=pool.serve()), daemon=True)
    serving.start()
    time.sleep(0.05)
    return pool, serving, result


def test_first_signal_drains_and_waits_for_the_slots():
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


def test_second_signal_stops_without_waiting_for_busy_slots():
    """The second signal ends every runner and returns at once, even with slots still busy with their VMs."""
    pool, serving, result = make_pool({"drains_promptly": False}, {"drains_promptly": False})
    pool.on_signal(signal.SIGINT, None)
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
def test_a_crashed_slot_drains_the_rest_and_exits_1(monkeypatch, slot_options):
    """
    A slot whose thread ends on an unexpected error makes the Pool drain and return 1, to be restarted: also when it
    was the only slot, or every slot crashed, before serve() first looked.
    """
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    pool, serving, result = make_pool(*slot_options)
    serving.join(timeout=5)
    assert result == {"code": 1}
    assert pool.crashed() == [slot.slot for slot in pool.slots if slot.crash]


def test_a_slot_that_crashes_while_draining_exits_1(monkeypatch):
    """A slot that crashes after draining began (stopping its VM, say) still makes serve() return 1."""
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    pool, serving, result = make_pool({"crash": "draining"}, {})
    pool.on_signal(signal.SIGTERM, None)
    serving.join(timeout=5)
    assert result == {"code": 1}


def test_release_idle_goes_on_past_a_github_error():
    """A slot whose runner can't be released is logged; the other slots' runners are still released."""
    draining = threading.Event()
    failing, other = FakeSlot("mac-1", draining), FakeSlot("mac-2", draining)

    def github_fails():
        raise GitHubError("no network")

    failing.release_if_idle = github_fails
    Pool(SimpleNamespace(require_ac_power=False), [failing, other], draining).release_idle()
    assert other.calls == ["release_if_idle"]
