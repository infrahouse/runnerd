"""
Tests for the clean-up of the slot that the slot image is made from, SLOT_CLEAN_SCRIPT, run with bash as the slot runs
it. Here the slot's files are a directory of the test's own, which the script's paths are moved into, and cloud-init,
timeout, sync and fstrim are stand-ins that record their arguments and touch nothing.

The stand-ins are bash scripts: on Windows these tests are skipped. The script runs in a slot, never on a host.
"""

import os
import pathlib
import re
import subprocess
import sys
from typing import List

import pytest

from runnerd import SLOT_CLEAN_SCRIPT, SLOT_CLEANED

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs the slot's script with bash stand-ins")

# The recipe that ran on EC2 on 2026-12-24, line for line: the script holds these lines, in this order.
RECIPE = [
    "# Its boot's own cloud-init first: it would write its files again after the clean-up.",
    "timeout 240 cloud-init status --wait > /dev/null 2>&1 || true",
    "# Not apt-get clean, which fails while Ubuntu's own daily update holds apt's lock.",
    "rm -f /var/cache/apt/archives/*.deb",
    "rm -f /etc/ssh/ssh_host_* /root/.ssh/authorized_keys /home/ubuntu/.ssh/authorized_keys",
    "rm -f /var/lib/systemd/random-seed /var/lib/docker/engine-id",
    "cloud-init clean --logs --machine-id --configs network ssh_config",
    "rm -rf /var/log/journal/*",
    "sync",
    "fstrim /",
]
# What a slot must not share with another, or keep of its build, by its path in the slot: the clean-up removes each.
REMOVED = [
    "var/cache/apt/archives/docker-ce_5%3a29.1.3-1~ubuntu.24.04~noble_amd64.deb",
    "var/cache/apt/archives/golang_2%3a1.22~2build1_amd64.deb",
    "etc/ssh/ssh_host_ed25519_key",
    "etc/ssh/ssh_host_ed25519_key.pub",
    "etc/ssh/ssh_host_ecdsa_key",
    "etc/ssh/ssh_host_ecdsa_key.pub",
    "etc/ssh/ssh_host_rsa_key",
    "etc/ssh/ssh_host_rsa_key.pub",
    "root/.ssh/authorized_keys",
    "home/ubuntu/.ssh/authorized_keys",
    "var/lib/systemd/random-seed",
    "var/lib/docker/engine-id",
    "var/log/journal/0123456789abcdef0123456789abcdef/system.journal",
    "var/log/journal/0123456789abcdef0123456789abcdef/user-1000.journal",
]
# What is beside those, and stays.
KEPT = [
    "var/cache/apt/archives/lock",
    "var/cache/apt/pkgcache.bin",
    "etc/ssh/sshd_config",
    "etc/ssh/ssh_config",
    "home/runner/.aws/config",
    "home/runner/actions-runner/run.sh",
    "var/lib/systemd/timesync/clock",
    "var/lib/docker/image/overlay2/repositories.json",
    "var/lib/runner-slot/ready",
]
# The stand-ins. Each records its name and arguments as a line of calls first.
STAND_INS = {
    # timeout <seconds> <command...>: runs the command.
    "timeout": 'shift\n"$@"\n',
    "cloud-init": """
case "$1" in
    status) exit "${CLOUD_INIT_STATUS_EXITS:-0}" ;;
    clean) exit "${CLOUD_INIT_CLEAN_EXITS:-0}" ;;
esac
exit 64
""",
    # What the slot still holds when its disk is synced.
    "sync": '(cd "$ROOT" && find . -type f | sort) > "$LEFT_AT_SYNC"\nexit "${SYNC_EXITS:-0}"\n',
    "fstrim": 'exit "${FSTRIM_EXITS:-0}"\n',
}


class Slot:
    """A slot's files, the stand-ins on PATH, and the clean-up's script, in a directory of the test's own."""

    def __init__(self, directory: pathlib.Path) -> None:
        """
        :param directory: where everything goes.
        """
        self.directory = directory
        self.root = directory / "root"
        for path in REMOVED + KEPT:
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("x\n", encoding="utf-8")
        self.calls = directory / "calls"
        self.left_at_sync = directory / "left-at-sync"
        self.script = directory / "runnerd-slot-clean.sh"
        self.bin = directory / "bin"
        self.bin.mkdir()
        for name, body in STAND_INS.items():
            program = self.bin / name
            program.write_text(f'#!/bin/bash\necho "{name}${{*:+ $*}}" >> "$CALLS"\n{body}', encoding="utf-8")
            program.chmod(0o755)

    def left(self) -> List[str]:
        """
        :return: the slot's files after the clean-up, by their paths in the slot.
        """
        return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*") if path.is_file())

    def recorded(self) -> List[str]:
        """
        :return: each stand-in's call, its name and arguments, in order.
        """
        return self.calls.read_text(encoding="utf-8").splitlines()

    def rooted(self) -> str:
        """
        The script with the slot's paths moved into the test's directory. Every path the script names must be one this
        knows: a script that named another would reach the files of the machine the tests run on.

        :return: the script's text.
        """
        text = re.sub(r"(?<= )/(?=(?:var|etc|root|home)/)", f"{self.root}/", SLOT_CLEAN_SCRIPT)
        for line in text.splitlines():
            if line.startswith("#"):
                continue
            for path in re.findall(r"(?<![\w.*-])/[^\s\"']*", line):
                assert path in ("/", "/dev/null") or path.startswith(f"{self.root}/"), f"{path} in: {line}"
        return text

    def run(self, **env: str) -> subprocess.CompletedProcess:
        """
        Runs the clean-up as the slot does: bash <script>.

        :param env: the stand-ins' settings: CLOUD_INIT_STATUS_EXITS, CLOUD_INIT_CLEAN_EXITS, SYNC_EXITS, FSTRIM_EXITS.
        :return: the finished script.
        """
        self.calls.write_text("", encoding="utf-8")
        self.script.write_text(self.rooted(), encoding="utf-8")
        environment = dict(
            os.environ,
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            CALLS=str(self.calls),
            ROOT=str(self.root),
            LEFT_AT_SYNC=str(self.left_at_sync),
            **env,
        )
        return subprocess.run(
            ["bash", str(self.script)], env=environment, capture_output=True, text=True, check=False, timeout=30
        )


@pytest.fixture(name="slot")
def fixture_slot(tmp_path: pathlib.Path) -> Slot:
    """
    :return: a slot's files and the stand-ins, in tmp_path.
    """
    return Slot(tmp_path)


def test_the_script_is_the_recipe_that_ran() -> None:
    """
    The script holds the recipe's lines, in order, and stops at the first step that fails; its last line prints what
    runnerd waits for.
    """
    lines = SLOT_CLEAN_SCRIPT.splitlines()
    assert lines[0] == "#!/bin/bash"
    places = [lines.index(line) for line in RECIPE]
    assert places == sorted(places)
    assert lines.index("set -euo pipefail") < places[0]
    assert lines[-1] == f'echo "{SLOT_CLEANED}"'
    assert places[-1] == len(lines) - 2


@pytest.mark.parametrize("path", REMOVED)
def test_the_clean_up_removes_what_no_two_slots_may_share(slot: Slot, path: str) -> None:
    """
    Each item goes: the packages apt downloaded, every SSH host key, root's and the default user's login keys, the
    random seed, Docker's engine ID, and the journal.
    """
    result = slot.run()
    assert result.returncode == 0, result.stderr
    assert not (slot.root / path).exists()


def test_the_clean_up_leaves_the_rest(slot: Slot) -> None:
    """What is beside those items stays: apt's lock, sshd's settings, the runner, Docker's images, the ready marker."""
    result = slot.run()
    assert result.returncode == 0, result.stderr
    assert slot.left() == sorted(KEPT)


def test_cloud_init_forgets_the_instance(slot: Slot) -> None:
    """
    cloud-init takes out its own state, its logs, the machine ID, and the network's and SSH's settings that it wrote:
    a slot made from the image is a new instance to it. That comes once this boot's cloud-init has finished, and the
    disk is synced and trimmed after it, last.
    """
    result = slot.run()
    assert result.returncode == 0, result.stderr
    assert slot.recorded() == [
        "timeout 240 cloud-init status --wait",
        "cloud-init status --wait",
        "cloud-init clean --logs --machine-id --configs network ssh_config",
        "sync",
        "fstrim /",
    ]


def test_everything_is_gone_before_the_disk_is_synced(slot: Slot) -> None:
    """By the sync, the slot holds none of the items, and not the script: what is synced is the cleaned slot."""
    result = slot.run()
    assert result.returncode == 0, result.stderr
    left = [path[2:] for path in slot.left_at_sync.read_text(encoding="utf-8").splitlines()]
    assert left == sorted(KEPT)
    assert not slot.script.exists()


def test_the_last_line_says_that_it_ran_to_its_end(slot: Slot) -> None:
    """Once every step has succeeded, the script prints SLOT_CLEANED, last, and exits 0."""
    result = slot.run()
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == SLOT_CLEANED


@pytest.mark.parametrize("code", ["1", "2", "124"])
def test_a_cloud_init_that_didnt_finish_well_doesnt_stop_the_clean_up(slot: Slot, code: str) -> None:
    """
    The wait for this boot's cloud-init may end on an error, a recoverable one (2), or the wait's own time (124): the
    clean-up goes on all the same, as the recipe did.
    """
    result = slot.run(CLOUD_INIT_STATUS_EXITS=code)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == SLOT_CLEANED
    assert slot.left() == sorted(KEPT)


@pytest.mark.parametrize("failing", ["CLOUD_INIT_CLEAN_EXITS", "SYNC_EXITS", "FSTRIM_EXITS"])
def test_a_step_that_fails_ends_it_before_its_last_line(slot: Slot, failing: str) -> None:
    """A clean-up that stops half-way exits non-zero and never prints its last line."""
    result = slot.run(**{failing: "1"})
    assert result.returncode != 0
    assert SLOT_CLEANED not in result.stdout


def test_a_script_that_arrived_empty_exits_0_and_says_nothing(tmp_path: pathlib.Path) -> None:
    """
    Why the exit code alone isn't enough: an empty file, which is what a snap can get in place of the script, runs
    without an error. It prints nothing, and so not the last line.
    """
    empty = tmp_path / "empty.sh"
    empty.write_text("", encoding="utf-8")
    result = subprocess.run(["bash", str(empty)], capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == 0
    assert result.stdout == ""
