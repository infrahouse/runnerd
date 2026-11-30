"""Tests for Multipass.stop(): an instance a recovery left Unknown or Suspended must not block its slot forever."""

import json
import threading

import pytest

from runnerd import Config, Multipass, MultipassError, Slot


def test_reset_after_a_recovery_left_the_slot_unknown(cli, tmp_path):
    """reset() forces off a slot multipass reports Unknown, then restores and starts it, instead of failing forever."""
    path = tmp_path / "windows.json"
    raw = {"org": "o", "host": "windows", "multipass": "m", "slots": 1, "labels": ["ci"], "token_file": "/dev/null"}
    path.write_text(json.dumps(raw), encoding="utf-8")
    cli.instances = {"windows-1": "Unknown"}
    slot = Slot("windows-1", Config(str(path)), Multipass("m"), github=None, draining=threading.Event())
    slot.reset()
    assert [call[0] for call in cli.calls if call[0] != "list"] == ["stop", "restore", "start", "exec"]
    assert cli.commands("stop") == [["stop", "--force", "windows-1"]]
    assert cli.commands("restore") == [["restore", "windows-1.clean", "--destructive"]]


@pytest.mark.parametrize("discard", [False, True])
def test_stop_running_instance_gracefully(cli, discard):
    """A Running instance gets a graceful stop, whatever happens to the slot next."""
    cli.instances = {"mac-1": "Running"}
    Multipass("multipass").stop("mac-1", discard=discard)
    assert cli.commands("stop") == [["stop", "mac-1"]]
    assert cli.instances["mac-1"] == "Stopped"


@pytest.mark.parametrize("instances", [{}, {"mac-1": "Stopped"}])
def test_stop_nothing_to_stop(cli, instances):
    """A missing or Stopped instance isn't stopped again."""
    cli.instances = dict(instances)
    Multipass("multipass").stop("mac-1", discard=True)
    assert not cli.commands("stop")


@pytest.mark.parametrize("state", ["Unknown", "Suspended", "Starting", "Delayed Shutdown"])
def test_stop_forces_off_what_multipass_wont_stop_gracefully(cli, state):
    """A slot left Unknown or Suspended (by a recovery, say) is forced off when it's about to be restored anyway."""
    cli.instances = {"mac-1": state}
    Multipass("multipass").stop("mac-1", discard=True)
    assert cli.commands("stop") == [["stop", "--force", "mac-1"]]
    assert cli.instances["mac-1"] == "Stopped"


def test_stop_forces_off_a_running_instance_that_doesnt_stop(cli):
    """A Running slot whose graceful stop fails is forced off when it's about to be restored anyway."""
    cli.instances = {"mac-1": "Running"}
    cli.refuse_graceful_stop = True
    Multipass("multipass").stop("mac-1", discard=True)
    assert cli.commands("stop") == [["stop", "mac-1"], ["stop", "--force", "mac-1"]]
    assert cli.instances["mac-1"] == "Stopped"


@pytest.mark.parametrize("state", ["Unknown", "Suspended"])
def test_stop_before_a_snapshot_refuses_to_force(cli, state):
    """Before a snapshot (build), an instance that isn't Running is an error, not a forced power-off."""
    cli.instances = {"mac-1": state}
    with pytest.raises(MultipassError, match=f"mac-1 is {state}"):
        Multipass("multipass").stop("mac-1")
    assert not cli.commands("stop")


def test_stop_before_a_snapshot_doesnt_force_a_failed_stop(cli):
    """Before a snapshot (build), a graceful stop that fails is an error, not a forced power-off."""
    cli.instances = {"mac-1": "Running"}
    cli.refuse_graceful_stop = True
    with pytest.raises(MultipassError, match="stop failed"):
        Multipass("multipass").stop("mac-1")
    assert cli.commands("stop") == [["stop", "mac-1"]]
