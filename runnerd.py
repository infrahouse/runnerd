#!/usr/bin/env python3
"""runnerd: ephemeral GitHub Actions runners in Multipass VMs, on a workstation or a Linux host.

Each slot is an Ubuntu 24.04 VM built once from base.yaml, with what the config adds (packages, apt repositories and
images to pre-pull), and snapshotted, stopped, as "clean". For every job, runnerd restores the slot to that snapshot,
boots it, asks GitHub for a just-in-time (JIT) registration, and starts the runner in the slot with it. The runner takes
one job and exits, GitHub drops the registration, and the slot is restored again: nothing a job leaves behind reaches
the next one.

Commands:
  build    create the slots from base.yaml and the config's contents, and snapshot them (once, and after changing
           either: --force)
  run      keep every slot serving jobs until stopped
  status   show the slots
  destroy  delete the slots
  slot-image     Linux, as root: build one slot, clean it, and export its disk to --output: the image that hosts make
                 their slots from
  slot-image-id  print the ID of the slot image the config asks for: a SHA-256 of what goes into it

Stopping `run`: the first SIGINT or SIGTERM drains (no new runners; idle ones are deregistered; busy ones finish their
job). A second one stops runnerd at once, without waiting for a slot busy with its VM. It doesn't stop the VMs: a job
in progress can run on, unwatched, until the next `run` restores its slot.

Python 3.9 or later, standard library only.
"""

import argparse
import contextlib
import hashlib
import http.client
import json
import logging
import os
import platform
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from types import FrameType, TracebackType
from typing import IO, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple, Type

API_URL = "https://api.github.com"
SNAPSHOT = "clean"
# setup-runner-slot in base.yaml writes it last; a slot without it isn't usable.
READY_MARKER = "/var/lib/runner-slot/ready"
RUNNER_SCRIPT_PATH = "/tmp/runner.sh"
# The kernel's ID of the boot a slot's VM is in, which every user can read: a new one, at random, every boot. A slot
# that has booted since its runner started is in another boot, and nothing starts the runner at boot: it's gone (see
# Multipass.runner and runner_alive). RUNNER_SCRIPT has the path too.
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
BOOT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The runner's side of a slot, run as the runner user (see Multipass.runner, follow and runner_alive):
#   run <jitconfig> <boot ID>
#                    runs the runner for one job with its output in a file, and follows the file until the runner
#                    exits (tail --pid). The session ends when the runner does, whatever the job left running. Only in
#                    the boot whose ID runnerd read before it sent the script: in another boot, the runner doesn't
#                    start (exit 3), as runnerd takes a slot that has booted since for one whose runner is gone.
#   alive            prints "alive" while the runner runs, "gone" once it doesn't, and nothing (exit 1) when it can't
#                    tell.
#   follow           follows the file again until the runner exits: for when the session that ran it dropped.
# alive and follow find the runner by its command line, not by a record of its process ID: the session could drop
# before such a record is written, and a job (the runner user has sudo) could remove it. They match the whole
# invocation that run starts, from its start: a process that merely mentions run.sh (tail -f run.sh, say) isn't the
# runner. The slot is restored before every job, so the only such process in it is the runner.
RUNNER_SCRIPT = """#!/bin/bash
set -u
runner=/home/runner/actions-runner/run.sh
log=/home/runner/runner.log
# The runner's command line as pgrep -f reads it, its arguments joined by spaces: /bin/bash, run.sh, --jitconfig.
invocation="^/bin/bash ${runner//./[.]} --jitconfig "
case "${1:-}" in
    run)
        boot=$(cat /proc/sys/kernel/random/boot_id 2> /dev/null)
        if [ -z "$boot" ] || [ "$boot" != "${3:-}" ]; then
            echo "the slot is in boot ${boot:-?}, not ${3:-?}, which runnerd read: not starting the runner" >&2
            exit 3
        fi
        # There is no EC2 instance metadata service here. Without this, every AWS SDK client a job creates without
        # credentials first waits about 2 s for one to answer; the jobs' processes inherit it from the runner.
        export AWS_EC2_METADATA_DISABLED=true
        # UTC, as on GitHub's and the organization's runners. A slot built before base.yaml set the time zone has
        # the host's.
        export TZ=UTC
        /bin/bash "$runner" --jitconfig "$2" > "$log" 2>&1 < /dev/null &
        pid=$!
        tail -n +1 -F --pid="$pid" "$log" 2> /dev/null
        wait "$pid"
        ;;
    alive)
        # pgrep exits 0 when a process matches and 1 when none does; anything else is pgrep failing, not an answer.
        pgrep -f -- "$invocation" > /dev/null
        found=$?
        case $found in
            0) echo alive ;;
            1) echo gone ;;
            *) echo "pgrep exited $found" >&2; exit 1 ;;
        esac
        ;;
    follow)
        # No runner to follow: the session ends at once, and the slot asks alive again.
        pid=$(pgrep -o -f -- "$invocation") || exit 0
        tail -n 0 -F --pid="$pid" "$log" 2> /dev/null
        ;;
    *)
        echo "usage: $0 run <jitconfig> <boot ID> | alive | follow" >&2
        exit 2
        ;;
esac
"""
# A pool's slot contents (see SlotContents): the forms their values take. Config checks each value when it loads, and
# SLOT_CONTENTS_SCRIPT again in the slot, with copies of these patterns that the tests hold the same. None of them lets
# in whitespace, a quote, ;, $, a backtick, a parenthesis or a leading -: a value can't be read as more than itself.
# A Debian package's name, as Debian's policy has it (5.6.1), and not ending in -, which apt-get install reads as a
# package to remove. The slot's script also checks that apt knows a package of that exact name before it installs any.
CONTENTS_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]*[a-z0-9+.]")
# An image docker pull takes: [registry[:port]/]path[:tag][@sha256:digest], as Docker's reference grammar has it.
CONTENTS_IMAGE = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::[0-9]+)?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?"
)
CONTENTS_IMAGE_LENGTH = 255
# A repository's URL and its key's: https, a host, a port if need be, and a path. No user, query or fragment.
CONTENTS_URL = re.compile(r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~+/-]*)?")
# A repository's suite, and each of its components.
CONTENTS_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# A repository's name, which names its keyring and its source in the slot: runnerd-<name>.gpg, runnerd-<name>.sources.
CONTENTS_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# A key's full fingerprint: 40 hex digits (an OpenPGP v4 key), or 64 (v5 and v6), in uppercase.
CONTENTS_FINGERPRINT = re.compile(r"[0-9A-F]{40}|[0-9A-F]{64}")
# Where runnerd puts a pool's contents in a slot, as a JSON document, and the script that installs them.
CONTENTS_PATH = "/tmp/runnerd-slot-contents.json"
CONTENTS_SCRIPT_PATH = "/tmp/runnerd-slot-contents.py"
# What SLOT_CONTENTS_SCRIPT prints last, once the contents are in: for the slot image, SlotContents.install takes
# nothing less for proof that the script ran to its end. The tests hold the script's own line to it.
CONTENTS_INSTALLED = "runnerd-slot-contents: the pool's contents are in"
# The script that installs a pool's contents in a slot, as root, run by SlotContents.install.
SLOT_CONTENTS_SCRIPT = r'''#!/usr/bin/python3
"""
runnerd's slot contents: adds a pool's apt repositories, packages and images to a slot, as root (see SlotContents in
runnerd.py). runnerd sends this script and the contents, a JSON document, with multipass transfer, and runs it once
base.yaml's setup has finished in the slot, before the slot is stopped and snapshotted:

    sudo python3 -I /tmp/runnerd-slot-contents.py /tmp/runnerd-slot-contents.json

Every value is data. Each is checked here again, against the form runnerd checked when the config loaded, and reaches
a program only as an argument of its own, never through a shell. The one place a value is written as text is a
repository's deb822 source, once the check has shown that it holds no whitespace: it can't add a field, a source or a
key there.

A repository's key is trusted only by its fingerprint: the file at the key's URL must hold one primary key, whose
fingerprint is the config's. That key alone goes into the repository's own keyring, which the repository's source, and
nothing else, names in Signed-By.

Progress goes to standard output. On a failure, the last line on standard error says what failed, and the exit code is
1; on success, the script removes itself and the document.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional

KEYRINGS = "/etc/apt/keyrings"
SOURCES = "/etc/apt/sources.list.d"
# The forms runnerd checks when the config loads (CONTENTS_* in runnerd.py): the tests hold the two the same.
PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]*[a-z0-9+.]")
IMAGE = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::[0-9]+)?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?"
)
IMAGE_LENGTH = 255
URL = re.compile(r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~+/-]*)?")
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
FINGERPRINT = re.compile(r"[0-9A-F]{40}|[0-9A-F]{64}")
REPOSITORY_KEYS = {"name", "url", "suite", "components", "key_url", "key_fingerprint"}
# apt waits this long for a lock another apt holds (unattended-upgrades, soon after a boot) instead of failing at once.
APT_LOCK = "DPkg::Lock::Timeout=300"
# How many lines of a failed program's output its error carries: apt's errors (E:, Err:) if it says any.
CAUSE_LINES = 3
# How much of a URL, of a list of packages, or of a line of a program's output an error carries.
CONTEXT_CHARACTERS = 200


class ContentsError(Exception):
    """What failed, in one line: the item and its cause first, then where it came from."""


class Deb822:
    """
    One apt source in deb822 form, written field by field. A field's name is a word, and each of its values one token
    of printable characters: this checks both itself, whatever checked the values before, so that no value can end its
    field, add a field, or start another source.
    """

    FIELD = re.compile(r"[A-Z][A-Za-z-]*")
    TOKEN = re.compile(r"[!-~]+")

    def __init__(self) -> None:
        self.lines: List[str] = []

    def field(self, name: str, *values: object) -> "Deb822":
        """
        :param name: the field, such as URIs.
        :param values: its values, one token each; written apart by a space.
        :return: the source, to add the next field to.
        :raises ContentsError: when the name isn't a word, a value isn't one token, or there is no value.
        """
        if not isinstance(name, str) or not self.FIELD.fullmatch(name):
            raise ContentsError(f"a source's field name {name!r} isn't a word")
        if not values:
            raise ContentsError(f"a source's {name} has no value")
        for value in values:
            if not isinstance(value, str) or not self.TOKEN.fullmatch(value):
                raise ContentsError(f"a source's {name} holds {value!r}, not one token of printable characters")
        self.lines.append(f"{name}: {' '.join(values)}\n")
        return self

    def text(self) -> str:
        """
        :return: the source, a line per field.
        """
        return "".join(self.lines)


class Contents:
    """The pool's contents, checked, and how they go into the slot."""

    def __init__(self, document: object) -> None:
        """
        :param document: the contents, as runnerd sent them.
        :raises ContentsError: when the document or a value in it isn't of the form runnerd takes.
        """
        if not isinstance(document, dict) or not set(document) <= {"apt_repositories", "packages", "prepull_images"}:
            raise ContentsError("the contents aren't an object of apt_repositories, packages and prepull_images")
        self.repositories: List[Dict[str, object]] = self._list(document, "apt_repositories", dict)
        self.packages: List[str] = self._list(document, "packages", str)
        self.images: List[str] = self._list(document, "prepull_images", str)
        for package in self.packages:
            self._check("package", package, PACKAGE)
        for image in self.images:
            self._check("image", image, IMAGE, IMAGE_LENGTH)
        names = set()
        for repository in self.repositories:
            if set(repository) != REPOSITORY_KEYS:
                raise ContentsError(f"a repository has keys {sorted(repository)}, not {sorted(REPOSITORY_KEYS)}")
            self._check("repository name", repository["name"], NAME)
            self._check("url", repository["url"], URL)
            self._check("key_url", repository["key_url"], URL)
            self._check("suite", repository["suite"], WORD)
            components = repository["components"]
            if not isinstance(components, list) or not components:
                raise ContentsError(f"repository {repository['name']}: components {components!r} isn't a list of any")
            for component in components:
                self._check("component", component, WORD)
            self._check("key_fingerprint", repository["key_fingerprint"], FINGERPRINT)
            if repository["name"] in names:
                raise ContentsError(f"two repositories named {repository['name']}")
            names.add(repository["name"])

    def install(self) -> None:
        """
        Adds the repositories, updates apt's lists, checks that apt knows each package by its exact name and installs
        them, then pulls the images, in that order.

        :raises ContentsError: at the first step that fails, saying what failed.
        """
        for repository in self.repositories:
            self._add(repository)
        if self.repositories or self.packages:
            self._update()
        if self.packages:
            self._check_names()
            packages = f" (packages: {self._bounded(', '.join(self.packages))})"
            argv = ["apt-get", "-o", APT_LOCK, "install", "-y", "--", *self.packages]
            self._run(argv, "apt-get install failed", packages)
            print(f"installed {len(self.packages)} packages: {', '.join(self.packages)}")
        for image in self.images:
            self._run(["docker", "pull", "--quiet", "--", image], f"image {image} didn't pull")
            print(f"pulled {image}")

    def _add(self, repository: Dict[str, object]) -> None:
        """
        Downloads the repository's key, checks it, and only then writes the key into the repository's own keyring and
        the repository's source, which names that keyring in Signed-By.

        :param repository: the repository, checked.
        :raises ContentsError: when the key doesn't download, gpg can't read it, it isn't the one key the config's
            fingerprint names, or the source can't be written as one.
        """
        name, key_url, fingerprint = repository["name"], str(repository["key_url"]), repository["key_fingerprint"]
        origin = f" (from {self._bounded(key_url)})"
        with tempfile.TemporaryDirectory() as scratch:
            key, home = os.path.join(scratch, "key"), os.path.join(scratch, "gnupg")
            os.mkdir(home, 0o700)
            curl = ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "3"]
            argv = [*curl, "--proto", "=https", "--proto-redir", "=https", "--output", key, key_url]
            self._run(argv, f"repository {name}: its key didn't download", origin)
            gpg = ["gpg", "--batch", "--no-tty", "--homedir", home]
            what = f"repository {name}: gpg can't read its key"
            listing = self._run([*gpg, "--with-colons", "--show-keys", key], what)
            found = self._primaries(listing)
            if found != [fingerprint]:
                shown = ", ".join(found[:3]) + (f" and {len(found) - 3} more" if len(found) > 3 else "")
                raise ContentsError(
                    f"repository {name}: its key has fingerprint {shown or 'none'}, not {fingerprint} as the config "
                    f"says{origin}"
                )
            self._run([*gpg, "--import", key], f"repository {name}: gpg can't import its key {fingerprint}")
            exported = self._run([*gpg, "--export", fingerprint], f"repository {name}: gpg can't export its key")
        if not exported:
            raise ContentsError(f"repository {name}: gpg exported nothing for its key {fingerprint}")
        keyring = f"{KEYRINGS}/runnerd-{name}.gpg"
        source = (
            Deb822()
            .field("Types", "deb")
            .field("URIs", repository["url"])
            .field("Suites", repository["suite"])
            .field("Components", *repository["components"])
            .field("Signed-By", keyring)
            .text()
        )
        os.makedirs(KEYRINGS, 0o755, exist_ok=True)
        self._write(keyring, exported)
        path = f"{SOURCES}/runnerd-{name}.sources"
        self._write(path, source.encode())
        print(f"repository {name}: key {fingerprint} checked, in {keyring}; source {path}")

    @staticmethod
    def _bounded(text: str) -> str:
        """
        :param text: context for an error: a URL, a list.
        :return: the text, cut to CONTEXT_CHARACTERS.
        """
        return text if len(text) <= CONTEXT_CHARACTERS else text[:CONTEXT_CHARACTERS] + "..."

    @classmethod
    def _cause(cls, result: subprocess.CompletedProcess) -> str:
        """
        :param result: a program that failed.
        :return: why, for an error: its first CAUSE_LINES reasons (see _reasons), each cut to CONTEXT_CHARACTERS, on one
            line.
        """
        return " | ".join(line[:CONTEXT_CHARACTERS] for line in cls._reasons(result)[:CAUSE_LINES]) or "it said nothing"

    @staticmethod
    def _check(what: str, value: object, form: "re.Pattern", length: Optional[int] = None) -> None:
        """
        :param what: what the value is, for the error.
        :param value: the value.
        :param form: its form.
        :param length: its longest length, if any.
        :raises ContentsError: when the value isn't a string of that form.
        """
        if not isinstance(value, str) or not form.fullmatch(value) or (length is not None and len(value) > length):
            raise ContentsError(f"{what} {value!r} isn't of the form runnerd takes")

    def _check_names(self) -> None:
        """
        Checks that apt knows a package by each name, exactly. Given a name it doesn't know, apt-get install reads it as
        a pattern (libzstd. selects libzstd1), or, ending in + or -, as a package to install or to remove.

        :raises ContentsError: naming the first package that apt doesn't know, and the others.
        """
        listed = self._run(["apt-cache", "pkgnames"], "apt-cache can't list the packages apt knows")
        known = set(listed.decode("utf-8", errors="replace").split())
        unknown = [package for package in self.packages if package not in known]
        if unknown:
            more = f", nor {self._bounded(', '.join(unknown[1:]))}" if unknown[1:] else ""
            raise ContentsError(f"package {unknown[0]}: apt knows no package of that exact name{more}")

    @staticmethod
    def _execute(argv: List[str], what: str, context: str = "") -> subprocess.CompletedProcess:
        """
        :param argv: a program, by name (sudo's PATH finds it), and its arguments.
        :param what: what is done, for the error.
        :param context: where the item comes from, for the error.
        :return: the finished program, its output as bytes, whatever its exit code.
        :raises ContentsError: when the program can't start.
        """
        environment = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
        try:
            return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, env=environment, check=False)
        except OSError as error:
            raise ContentsError(f"{what}: could not run {argv[0]}: {error.strerror or error}{context}") from None

    @staticmethod
    def _list(document: Dict[str, object], key: str, kind: type) -> list:
        """
        :param document: the contents.
        :param key: one of their keys.
        :param kind: the type of its items.
        :return: its list, empty when the key is left out.
        :raises ContentsError: when it isn't a list of that type.
        """
        value = document.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, kind) for item in value):
            raise ContentsError(f"{key} isn't a list of {kind.__name__}")
        return value

    @staticmethod
    def _primaries(listing: bytes) -> List[str]:
        """
        :param listing: what gpg --with-colons --show-keys printed for a key file.
        :return: the fingerprint of each primary key in it, in order: the fpr record after each pub.
        """
        found, after = [], None
        for line in listing.decode("utf-8", errors="replace").splitlines():
            fields = line.split(":")
            if fields[0] in ("pub", "sub", "sec", "ssb"):
                after = fields[0]
            elif fields[0] == "fpr" and len(fields) > 9:
                if after == "pub":
                    found.append(fields[9].upper())
                after = None
        return found

    @staticmethod
    def _reasons(result: subprocess.CompletedProcess) -> List[str]:
        """
        :param result: a program that failed.
        :return: the lines that say why, whole: its errors as apt marks them (Err:, E:), or else its warnings (W:), or
            else its last CAUSE_LINES lines.
        """
        lines = [
            line.strip()
            for output in (result.stdout, result.stderr)
            for line in output.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        errors = [line for line in lines if line.startswith(("Err:", "E:"))]
        warnings = [line for line in lines if line.startswith("W:")]
        return errors or warnings or lines[-CAUSE_LINES:]

    @classmethod
    def _run(cls, argv: List[str], what: str, context: str = "") -> bytes:
        """
        :param argv: a program, by name, and its arguments.
        :param what: what is done, for the error.
        :param context: where the item comes from, for the error: after the cause.
        :return: the program's standard output.
        :raises ContentsError: when the program can't start or exits non-zero: what failed, the exit code and the
            program's errors, then the context.
        """
        result = cls._execute(argv, what, context)
        if result.returncode != 0:
            raise ContentsError(f"{what}: {argv[0]} exited {result.returncode}: {cls._cause(result)}{context}")
        return result.stdout

    def _update(self) -> None:
        """
        Updates apt's lists. Any source that doesn't answer fails it (--error-on=any): apt itself would only warn.

        :raises ContentsError: when the update fails, naming the repositories whose URLs apt's errors name.
        """
        result = self._execute(["apt-get", "-o", APT_LOCK, "update", "--error-on=any"], "apt-get update failed")
        if result.returncode != 0:
            cause = self._cause(result)
            # In apt's whole error lines, not in the cause cut for the error: a long URL can end past the cut. A URL is
            # the repository's when its suite (" noble") or its dists/ follows it: a URL that only begins another isn't.
            reasons = self._reasons(result)
            failed = [
                repository
                for repository in self.repositories
                if any(
                    re.search(re.escape(str(repository["url"]).rstrip("/")) + r"(?:/dists/|/? )", line)
                    for line in reasons
                )
            ]
            what = "apt-get update failed"
            context = ""
            if failed:
                what += f" for repository {', '.join(str(repository['name']) for repository in failed)}"
                context = f" ({self._bounded(', '.join(str(repository['url']) for repository in failed))})"
            raise ContentsError(f"{what}: apt-get exited {result.returncode}: {cause}{context}")
        print("apt's lists are up to date")

    @staticmethod
    def _write(path: str, data: bytes) -> None:
        """
        Writes a file that anyone may read, as apt's keyrings and sources are.

        :param path: the file.
        :param data: what it holds.
        """
        with open(path, "wb") as written:
            written.write(data)
        os.chmod(path, 0o644)


def main() -> int:
    """
    :return: 0 once the contents are in; 1 when they failed, with what failed as the last line on standard error.
    """
    if len(sys.argv) != 2:
        print("usage: runnerd-slot-contents.py <contents.json>", file=sys.stderr)
        return 2
    try:
        with open(sys.argv[1], encoding="utf-8") as document:
            contents = Contents(json.load(document))
        contents.install()
    except (OSError, ValueError, ContentsError) as error:
        print(f"runnerd-slot-contents: {error}", file=sys.stderr)
        return 1
    for path in (sys.argv[1], sys.argv[0]):
        os.remove(path)
    print("runnerd-slot-contents: the pool's contents are in")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
# Where runnerd puts the clean-up's script in the slot that the slot image is made from (see SlotImage).
SLOT_CLEAN_SCRIPT_PATH = "/tmp/runnerd-slot-clean.sh"
# What the clean-up prints last, once every step of it has succeeded: SlotImage exports nothing without it.
SLOT_CLEANED = "runnerd-slot-clean: cleaned"
# The clean-up of the slot that the slot image is made from, run as root in the slot's second boot, last thing before
# the slot stops and its disk is exported (SlotImage._clean). It takes out what must differ between the slots made from
# the image, or must not be shared: the SSH host keys, the keys that may log in, the machine ID, the random seed,
# Docker's engine ID, cloud-init's state (so that each new slot is a new instance to it, with keys, a name and a
# network of its own), and the logs. It is the recipe that ran on EC2 on 2026-12-24 (SEC-91). Any step that fails ends
# it (set -e) before its last line, which is how runnerd knows that it ran to its end: a script that never reached the
# slot exits 0 as well.
SLOT_CLEAN_SCRIPT = """#!/bin/bash
# runnerd's clean-up of the slot that the slot image is made from (see SLOT_CLEAN_SCRIPT in runnerd.py).
set -euo pipefail
# Its boot's own cloud-init first: it would write its files again after the clean-up.
timeout 240 cloud-init status --wait > /dev/null 2>&1 || true
# Not apt-get clean, which fails while Ubuntu's own daily update holds apt's lock.
rm -f /var/cache/apt/archives/*.deb
rm -f /etc/ssh/ssh_host_* /root/.ssh/authorized_keys /home/ubuntu/.ssh/authorized_keys
rm -f /var/lib/systemd/random-seed /var/lib/docker/engine-id
cloud-init clean --logs --machine-id --configs network ssh_config
rm -rf /var/log/journal/*
# This script itself, which is no part of a slot.
rm -f -- "$0"
sync
fstrim /
echo "runnerd-slot-clean: cleaned"
"""
# On a Mac that serves only on AC power: how often the power source is checked (Pool.watch_power, Slot.park).
POWER_POLL_SECONDS = 30
# While serving, run checks this often whether a slot has crashed.
SLOT_POLL_SECONDS = 30
# While draining, run checks this often whether the slots have stopped.
DRAIN_POLL_SECONDS = 1
# A multipass command that doesn't say otherwise gets this long; past it, it's killed and the slot retries.
MULTIPASS_TIMEOUT_SECONDS = 120
# Mac and Windows, and run's relaunch: multipass launch gets this long, and so does cloud-init after it.
LAUNCH_TIMEOUT_SECONDS = 1800
# Linux, build: a slot's launch, cloud-init and ready check share this many seconds; past it, the launch has hung, and
# build deletes the slot and builds it again (see Build). Sized from the EC2 builds of 2026-12-11: 3 slots at once took
# 260 to 275 s and 6 took 332 to 365 s, each in all (launch, stop and snapshot), about 30 s more per slot building at
# once. multipass launch gets 450 s of it (see LAUNCH_REPORT_SECONDS): 85 s more than the slowest of those builds took
# in all, room for 2 or 3 more slots at once.
LAUNCH_BUDGET_SECONDS = 480
# Linux, build: the slots whose launch hung are launched again with this budget, once the other slots have launched and
# before any of them installs the pool's contents: alone, or with the few that hung with them, while no other slot
# launches or installs anything. 3 slots at once were built in 260 to 275 s in all; multipass launch gets 330 s.
RETRY_BUDGET_SECONDS = 360
# Linux, build: the other waits of a slot's build, bounded so that a slot that hangs twice fails the build within 25
# minutes (see Build): the multipass list before a slot's first launch, the stop, and the snapshot. On EC2 a slot's
# whole build took 365 s at most, the launch (apt, Docker, the runner, an image) most of it. There is no list before
# the stop: a list asks every running instance for its addresses, so beside a slot whose launch hangs it waits on that
# slot, and the lists of the slots that launched together queue behind it and each other.
BUILD_LIST_SECONDS = 30
BUILD_STOP_SECONDS = 90
BUILD_SNAPSHOT_SECONDS = 90
# Linux, build: a slot's contents (see SlotContents) get this long, their two transfers and their install together, on
# top of the launch's budget: slow contents fail the slot, and are never taken for a hung launch (see Build). apt's
# numbers for ec2.json's contents on top of base.yaml's packages: 313 packages, 365 MB to download, 1279 MB installed
# (Ubuntu 24.04, amd64, 2026-12-21). A whole slot's build, with base.yaml's apt, Docker, the runner and an image, took
# 260 to 365 s on EC2 on 2026-12-11. 600 s is over twice that: room for a slower mirror, or more slots at once.
CONTENTS_SECONDS = 600
# ... of which a transfer, of the contents' document or of their script, gets this much at most.
CONTENTS_TRANSFER_SECONDS = 30
# How much of the script's last line, which says what failed, the error carries.
CONTENTS_CAUSE_LENGTH = 1000
# multipass stop and snapshot, where nothing says otherwise: Mac and Windows, and run.
STOP_TIMEOUT_SECONDS = 300
SNAPSHOT_TIMEOUT_SECONDS = 600
# multipass launch is told to give up this long before the budget runs out, so that it says what it was waiting for
# before runnerd kills it.
LAUNCH_REPORT_SECONDS = 30
# The least cloud-init's status --wait and the ready check get after a launch that used up the budget.
LAUNCH_STEP_SECONDS = 15
# multipass launch's own --timeout ran out ("Timed out waiting for instance launch."), or multipassd's wait for the
# instance did ("timed out waiting for initialization to complete").
LAUNCH_TIMED_OUT = re.compile(r"timed out waiting for", re.IGNORECASE)
# After a hang: each command that looks into the slot (Build._diagnose), and how much of its output the log gets.
DIAGNOSE_SECONDS = 15
DIAGNOSE_LINES = 12
DIAGNOSE_LINE_LENGTH = 300
# Linux, build: multipass delete --purge, after a hang (Build._purge), and with --force over a slot that exists.
PURGE_SECONDS = 120
# The Multipass snap's daemon, as systemd and its journal name it.
MULTIPASSD_UNIT = "snap.multipass.multipassd"
# The slot that the slot image is made from (see SlotImage). No pool has a slot of this name: a pool's slots are
# <host>-<n>, and end in a number. The name holds nothing of the config, so the image holds nothing of the host that
# made it.
SLOT_IMAGE_NAME = "runnerd-slot-image"
# Where the Multipass snap keeps an instance's files, in a directory of the instance's name: its disk among them.
MULTIPASS_INSTANCES = "/var/snap/multipass/common/data/multipassd/vault/instances"
# How a slot's disk ends there: a slot launched from Ubuntu's image has a *.img, and one launched from an image file has
# a file of that file's name, slot.qcow2 say. Other files are beside it, cloud-init-config.iso among them.
SLOT_IMAGE_DISKS = (".img", ".qcow2")
# qemu-img, of Ubuntu's package qemu-utils, by its full path: it exports the disk.
QEMU_IMG = "/usr/bin/qemu-img"
# How the disk is exported, as qemu-img's arguments before the disk and the file. A compressed qcow2, which Multipass's
# own qemu reads: on EC2, 4.3 GB of disk made a file of 1.68 GB in 29 s (m7i-flex.xlarge, 2026-12-24). They are part of
# the image's ID.
SLOT_IMAGE_CONVERT = ["convert", "-O", "qcow2", "-c", "-m", "8", "-o", "compression_type=zstd,compat=1.1"]
# The export is written to a new file beside the output, <output>.<8 hex digits> and this, which gets the output's name
# once it is whole (see StagedImage).
SLOT_IMAGE_PARTIAL = ".partial"
# The file whose lock a slot-image holds while it makes an image, so that one runs at a time on a host (see
# SlotImageLock). In /run, where only root creates a file, and which every boot empties.
SLOT_IMAGE_LOCK = "/run/runnerd-slot-image.lock"
# slot-image's waits after the slot's build, which has Build's bounds. On EC2 the second boot, the clean-up and the
# stop took 17 s together, and the export 29 s (2026-12-24); the test that measured them gave the boot and the clean-up
# 300 s each, and a stop 120 s. The clean-up's script waits up to 240 s itself, for its boot's cloud-init. The export
# has over 20 times what it took there: room for a bigger disk, or fewer vCPUs.
SLOT_IMAGE_START_SECONDS = 300
SLOT_IMAGE_CLEAN_SECONDS = 300
SLOT_IMAGE_STOP_SECONDS = 120
SLOT_IMAGE_EXPORT_SECONDS = 600
# How much of a line that the clean-up or qemu-img said an error carries.
SLOT_IMAGE_SAID_CHARACTERS = 500
# What SlotImage itself does to make the image, as a number: its steps and their order, which the ID's other inputs
# don't show. Raise it with any change to them that changes what an image holds, so that no host takes an image made
# the old way for one made the new way.
SLOT_IMAGE_RECIPE = 1
# A slot's stop, restore and start take this lock, so the multipass daemon is asked for one change at a time.
LIFECYCLE = threading.Lock()
RETRY_SECONDS = 60
# Windows: after this many multipass commands in a row time out, runnerd restarts multipassd (see Multipass.recover).
RECOVER_AFTER_TIMEOUTS = 3
# ... and not more often than this.
RECOVER_INTERVAL_SECONDS = 600
# After a recovery has started multipassd again: how long runnerd waits for it to answer, and how often it asks.
RECOVER_WAIT_SECONDS = 300
RECOVER_POLL_SECONDS = 10
# Windows, at startup: how long multipassd gets to answer one multipass list before runnerd recovers it at once (see
# Multipass.recover_if_not_answering).
STARTUP_CHECK_SECONDS = 60
# token_command gets this long (see Config.token); past it, it's killed, and the slot retries, as for any GitHubError.
# ih-github runner-app-token signs in KMS and asks GitHub for the token: a second or two. 60 s leaves room for a slow
# start, or a call that's retried once, and is no more than a failed call costs a slot: it retries in RETRY_SECONDS.
TOKEN_COMMAND_SECONDS = 60
# How much of a failed token command's standard error the error carries, from its end: ih-github prints one line.
TOKEN_STDERR_CHARACTERS = 500
# A token: printable ASCII, no whitespace. Anything more (a second line, say) would go into a request's header, and
# http.client's error for a header it can't send repeats the header.
TOKEN_FORM = re.compile(r"[!-~]+")
# Once a token command has exited, or been killed after TOKEN_COMMAND_SECONDS: how long runnerd waits, at most, for
# the rest of its output and for a killed one to end (see TokenCommand).
TOKEN_KILL_SECONDS = 5
# What a credential looks like, for Redaction, wherever it starts, after a letter or an underscore too: GitHub's tokens
# (ghp_, gho_, ghu_, ghs_, ghr_ and github_pat_ with all that follows of base64url and dots, a stateless installation
# token's ghs_<id>_<header>.<payload>.<signature> among them; an installation token's older v1. form), a JWT such as a
# GitHub App's, and whatever follows Bearer.
CREDENTIAL_FORMS = re.compile(
    r"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_.-]{16,}"
    r"|v1\.[0-9a-f]{40}"
    r"|eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"
    r"|(?i:bearer)\s+[!-~]+"
)
# A runner is <runner_prefix>-<n>-<8 hex digits>, <n> its slot's number (see Slot.serve_one_job, LeftoverRunners).
# GitHub documents no rule for the name of a self-hosted runner, generate-jitconfig's name included. It does for the
# runners it hosts: 1 to 64 characters, letters, digits, ., - and _. runnerd keeps to that, and to a letter or a digit
# first (both read 2026-12-21):
# https://docs.github.com/en/rest/actions/self-hosted-runners#create-configuration-for-a-just-in-time-runner-for-an-organization
# https://docs.github.com/en/rest/actions/hosted-runners#create-a-github-hosted-runner-for-an-organization
RUNNER_NAME_LENGTH = 64
RUNNER_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
RUNNER_SUFFIX_DIGITS = 8
# How much of GitHub's answer to a failed request an error carries.
GITHUB_DETAIL_CHARACTERS = 500
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
# Linux: nft, which lists the kernel's ruleset for SlotRules, and the seconds it gets.
NFT = "/usr/sbin/nft"
NFT_SECONDS = 30
# Linux: the host's firewall rules for the slots (linux/*.nft): the name of their table, in each family, and the
# private IPv4 ranges that the inet table's set, private, holds. run starts no slot unless the rules are loaded (see
# SlotRules, which has the chains and their rules).
SLOT_RULES_TABLE = "runnerd_slots"
SLOT_RULES_PRIVATE = ["10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"]

LOG = logging.getLogger("runnerd")


class MultipassError(Exception):
    """
    A multipass command failed, timed out, or printed something runnerd can't read; or, on Windows, Hyper-V couldn't
    say how a slot's VM is. The slot retries.
    """


class MultipassTimeout(MultipassError):
    """
    A multipass command didn't finish in its time: runnerd killed it, or multipass gave up at its own --timeout. In a
    launch, that is a hang, which build on Linux takes for one (see Build).
    """


class SlotContentsError(MultipassError):
    """
    A pool's contents (see SlotContents) failed in a slot, or ran out of their time. Never a hang: build doesn't retry
    it, and the slot's build fails. The message says what failed. With reset: "relaunch", the slot retries, as for any
    MultipassError.
    """


class SlotImageError(Exception):
    """
    The slot image couldn't be made, or its ID couldn't be told: the message says which step failed, and why. No file
    has the output's name then, unless an earlier run left one, which is untouched.
    """


class GitHubError(Exception):
    """A GitHub API call failed, or the token couldn't be read. The slot retries."""


class SlotRulesError(Exception):
    """
    Linux: the host's firewall rules for the slots aren't loaded as they ship, or nft couldn't say whether they are.
    run starts no slot, and runnerd exits 1.
    """


def megabytes(size: str) -> int:
    """'512M', '4G', '4GB' -> megabytes."""
    match = re.fullmatch(r"(\d+)\s*([MG])B?", str(size).strip(), re.IGNORECASE)
    if not match:
        raise ValueError(f"{size!r} is not a size like 512M or 4G")
    return int(match.group(1)) * (1024 if match.group(2).upper() == "G" else 1)


def parse_dynamic_memory(raw: dict) -> dict:
    """Checks dynamic_memory's settings; returns them in megabytes."""
    missing = [key for key in ("minimum", "startup", "maximum") if key not in raw]
    if missing:
        raise ValueError(f"dynamic_memory is missing {', '.join(missing)}")
    minimum, startup, maximum = (megabytes(raw[key]) for key in ("minimum", "startup", "maximum"))
    buffer = int(raw.get("buffer", 20))
    if not minimum <= startup <= maximum:
        raise ValueError("dynamic_memory needs minimum <= startup <= maximum")
    if not 5 <= buffer <= 2000:
        raise ValueError("dynamic_memory's buffer is a percentage from 5 to 2000")
    return {"minimum": minimum, "startup": startup, "maximum": maximum, "buffer": buffer}


class LastLine:  # pylint: disable=too-few-public-methods
    """
    The last line that a script printed in a slot, as proof that the script ran to its end. A script that never
    reached the slot, or that stopped half-way, can exit 0 all the same: an empty file runs without an error.
    """

    @staticmethod
    def printed(stdout: str) -> Optional[str]:
        """
        The last whole line of a script's standard output. A line ends at a line feed, and only there: a carriage
        return, a vertical tab, a form feed or another character that a terminal or str.splitlines() takes for a line's
        end is part of its line here, and so is white space. So a line that merely ends like the one a script prints
        last, or holds it, isn't that line.

        :param stdout: the script's standard output, as Multipass.run returns it: a CRLF there is an LF already.
        :return: the last line, without the line feed that ends it; None when the output is empty, or doesn't end in a
            line feed: its last line isn't whole.
        """
        if not stdout.endswith("\n"):
            return None
        return stdout[:-1].rsplit("\n", 1)[-1]


class AptRepository(NamedTuple):
    """One of a pool's apt repositories, as the config names it (see SlotContents)."""

    name: str
    url: str
    suite: str
    components: List[str]
    key_url: str
    key_fingerprint: str


class SlotContents:
    """
    What a pool adds to base.yaml's slot, from its config: apt repositories, packages, and images to pre-pull. build
    installs them in each slot once it has launched, before its stop and its clean snapshot (see Build), and a relaunch
    at every launch (Slot.reset): install() sends them to the slot as a JSON document, beside SLOT_CONTENTS_SCRIPT,
    which installs them as root.

    Every value is checked here when the config loads, against a form that lets in nothing a shell, apt or a sources
    file would read as more than the value (CONTENTS_*); the script checks it again in the slot. A value reaches the
    slot as data: in the document, and from there as an argument of its own to curl, gpg, apt-get or docker, or as a
    field of the repository's deb822 source. A repository's key is trusted by its full fingerprint, and only for that
    repository: see SLOT_CONTENTS_SCRIPT.
    """

    def __init__(self, apt_repositories: List[AptRepository], packages: List[str], prepull_images: List[str]) -> None:
        """
        :param apt_repositories: the repositories, in the order they are added.
        :param packages: the packages, installed from Ubuntu's archive and the repositories together.
        :param prepull_images: the images docker pulls, in order.
        """
        self.apt_repositories = apt_repositories
        self.packages = packages
        self.prepull_images = prepull_images

    # --- Public properties ---

    @property
    def empty(self) -> bool:
        """
        :return: whether the config names no contents: the slots are then base.yaml's, and nothing is sent to them.
        """
        return not (self.apt_repositories or self.packages or self.prepull_images)

    # --- Public methods ---

    def document(self) -> bytes:
        """
        :return: the contents as the slot's script reads them: a JSON document with the config's keys and values.
        """
        return json.dumps(
            {
                "apt_repositories": [repository._asdict() for repository in self.apt_repositories],
                "packages": self.packages,
                "prepull_images": self.prepull_images,
            }
        ).encode()

    @classmethod
    def from_config(cls, raw: dict) -> "SlotContents":
        """
        Reads the contents' keys, apt_repositories, packages and prepull_images: each may be left out.

        :param raw: the config, as parsed JSON.
        :return: the contents; empty when the config names none.
        :raises ValueError: when a key isn't of its type, or a value isn't of its form.
        """
        packages = cls._strings(raw, "packages", "packages is a list of Debian package names, such as golang")
        for package in packages:
            cls._check(
                "packages",
                package,
                CONTENTS_PACKAGE,
                "a Debian package name (lowercase letters, digits, +, - and ., two or more, from a letter or digit, "
                "not ending in -)",
            )
        images = cls._strings(
            raw, "prepull_images", "prepull_images is a list of images to pre-pull, such as postgres:18"
        )
        for image in images:
            cls._check(
                "prepull_images",
                image,
                CONTENTS_IMAGE,
                f"an image (a name, and a registry, a tag or a sha256 digest if need be; {CONTENTS_IMAGE_LENGTH} "
                "characters at most)",
                CONTENTS_IMAGE_LENGTH,
            )
        listed = raw.get("apt_repositories")
        if listed is None:
            listed = []
        if not isinstance(listed, list) or not all(isinstance(entry, dict) for entry in listed):
            raise ValueError(
                f"apt_repositories is a list of repositories, each an object with {', '.join(AptRepository._fields)}"
            )
        names: Set[str] = set()
        return cls([cls._repository(entry, names) for entry in listed], packages, images)

    def install(self, multipass: "Multipass", name: str, budget: int, proof: bool = False) -> None:
        """
        Installs the contents in a slot that has launched and whose base.yaml setup is ready, as root: sends them, as
        document(), and SLOT_CONTENTS_SCRIPT with multipass transfer, from standard input, and runs the script. No
        value is in a multipass command's arguments. Nothing at all when the contents are empty.

        The two transfers and the script share the budget: a transfer gets CONTENTS_TRANSFER_SECONDS of it at most,
        and the script what is left. Running out of it is no hang (see Build): the contents are slow, or stuck.

        :param multipass: the multipass CLI.
        :param name: the slot.
        :param budget: seconds for the whole.
        :param proof: whether the script must also say that it ran to its end: CONTENTS_INSTALLED, as the last line it
            printed, whole (see LastLine). For the slot image, which other hosts take for one that has the contents: a
            script that reached the slot empty, or cut short, can exit 0 without having installed them. Left out,
            build's and a relaunch's own case: the exit code decides.
        :raises SlotContentsError: when a step fails or runs out of time; the error says what failed, as the script
            said it. With proof, also when the script exits 0 without its last line.
        """
        if self.empty:
            return
        started = time.monotonic()
        LOG.info("[%s] adding the pool's contents: %s", name, self.summary())
        try:
            for path, data in ((CONTENTS_PATH, self.document()), (CONTENTS_SCRIPT_PATH, SLOT_CONTENTS_SCRIPT.encode())):
                timeout = min(CONTENTS_TRANSFER_SECONDS, self._time_left(started, budget))
                multipass.run("transfer", "-", f"{name}:{path}", timeout=timeout, stdin=data)
        except MultipassError as error:
            raise SlotContentsError(f"the pool's contents couldn't be sent to the slot: {error}") from error
        script = ["sudo", "python3", "-I", CONTENTS_SCRIPT_PATH, CONTENTS_PATH]
        try:
            result = multipass.run("exec", name, "--", *script, check=False, timeout=self._time_left(started, budget))
        except MultipassTimeout as error:
            # The script may still run in the slot: build --force deletes the slot, and a relaunch does.
            raise SlotContentsError(f"the pool's contents took over {budget} s: slow, or stuck") from error
        except MultipassError as error:
            raise SlotContentsError(f"the pool's contents couldn't be installed: {error}") from error
        if result.returncode != 0:
            said = [line.strip() for line in result.stderr.splitlines() if line.strip()]
            cause = said[-1][:CONTENTS_CAUSE_LENGTH] if said else "it said nothing on its standard error"
            raise SlotContentsError(f"the pool's contents failed (exit {result.returncode}): {cause}")
        if proof and LastLine.printed(result.stdout) != CONTENTS_INSTALLED:
            raise SlotContentsError(
                f"the pool's contents exited 0 without their script's last line, {CONTENTS_INSTALLED!r}: the script "
                "never ran, or didn't run to its end, and the contents may not be in"
            )
        for line in result.stdout.splitlines():
            if line.strip():
                LOG.info("[%s] %s", name, line.strip())
        LOG.info("[%s] the pool's contents are in, after %d s", name, time.monotonic() - started)

    def summary(self) -> str:
        """
        :return: what the contents hold, for the log: how many of each, with the repositories' names and the images.
        """
        names = [repository.name for repository in self.apt_repositories]
        repositories = f"{len(names)} apt {'repository' if len(names) == 1 else 'repositories'}"
        packages = f"{len(self.packages)} package{'' if len(self.packages) == 1 else 's'}"
        images = f"{len(self.prepull_images)} image{'' if len(self.prepull_images) == 1 else 's'} to pre-pull"
        return ", ".join(
            [
                repositories + (f" ({', '.join(names)})" if names else ""),
                packages,
                images + (f" ({', '.join(self.prepull_images)})" if self.prepull_images else ""),
            ]
        )

    # --- Private methods ---

    @staticmethod
    def _check(key: str, value: object, form: "re.Pattern", what: str, length: Optional[int] = None) -> str:
        """
        :param key: where the value is in the config, for the error.
        :param value: the value.
        :param form: its form.
        :param what: what a value of that form is, for the error.
        :param length: its longest length, if any.
        :return: the value.
        :raises ValueError: when the value isn't a string of that form.
        """
        if not isinstance(value, str) or not form.fullmatch(value) or (length is not None and len(value) > length):
            raise ValueError(f"{key}: {value!r} isn't {what}")
        return value

    @classmethod
    def _repository(cls, raw: dict, names: Set[str]) -> AptRepository:
        """
        :param raw: one of apt_repositories, as the config has it.
        :param names: the names of the repositories before it, to which its own is added.
        :return: the repository, its fingerprint in uppercase.
        :raises ValueError: when a key is missing, unknown, or of the wrong type or form, or the name is taken.
        """
        missing = [key for key in AptRepository._fields if key not in raw]
        if missing:
            raise ValueError(f"apt_repositories: a repository is missing {', '.join(missing)}")
        unknown = sorted(set(raw) - set(AptRepository._fields))
        if unknown:
            raise ValueError(f"apt_repositories: a repository has keys runnerd doesn't take: {', '.join(unknown)}")
        url = "an https URL (a host, a port if need be, and a path of letters, digits and ._~+/-)"
        name = cls._check(
            "apt_repositories: name",
            raw["name"],
            CONTENTS_NAME,
            "a name (lowercase letters, digits and -, 63 at most, the first a letter or digit)",
        )
        word = "a {} (letters, digits and ._-, the first a letter or digit)"
        components = raw["components"]
        if not isinstance(components, list) or not components:
            raise ValueError('apt_repositories: components is a list of one or more components, such as ["main"]')
        fingerprint = raw["key_fingerprint"]
        # isascii(): str.upper() turns some other characters into letters, as "\ufb00" into "FF".
        if not (isinstance(fingerprint, str) and fingerprint.isascii()) or not CONTENTS_FINGERPRINT.fullmatch(
            fingerprint.upper()
        ):
            raise ValueError(
                f"apt_repositories: key_fingerprint: {fingerprint!r} isn't a full fingerprint: 40 hex digits (64 for "
                "the newer keys), without spaces"
            )
        if name in names:
            raise ValueError(f"apt_repositories: two repositories named {name!r}")
        names.add(name)
        return AptRepository(
            name=name,
            url=cls._check("apt_repositories: url", raw["url"], CONTENTS_URL, url),
            suite=cls._check("apt_repositories: suite", raw["suite"], CONTENTS_WORD, word.format("suite")),
            components=[
                cls._check("apt_repositories: components", component, CONTENTS_WORD, word.format("component"))
                for component in components
            ],
            key_url=cls._check("apt_repositories: key_url", raw["key_url"], CONTENTS_URL, url),
            key_fingerprint=fingerprint.upper(),
        )

    @staticmethod
    def _strings(raw: dict, key: str, message: str) -> List[str]:
        """
        :param raw: the config, as parsed JSON.
        :param key: a key that holds a list of strings.
        :param message: the error, when it doesn't.
        :return: the list; empty when the key is left out.
        :raises ValueError: when the key isn't a list of strings.
        """
        value = raw.get(key)
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(message)
        return value

    @staticmethod
    def _time_left(started: float, budget: int) -> int:
        """
        :param started: when the contents' install started, by time.monotonic().
        :param budget: its seconds.
        :return: the seconds left of the budget, in whole seconds, at least 1.
        """
        return max(1, int(started + budget - time.monotonic()))


class Redaction:  # pylint: disable=too-few-public-methods
    """
    Keeps credentials out of what runnerd says: out of its errors, and so out of its log. What a token command or
    GitHub says goes through scrub() before it goes into an error.
    """

    MARK = "[REDACTED]"

    @classmethod
    def scrub(cls, text: str, secrets: Iterable[str] = ()) -> str:
        """
        :param text: what a program or GitHub said.
        :param secrets: what must not show: the token, or what the token command printed. Each of them, and each of its
            words of 8 characters or more, is scrubbed.
        :return: the text with each secret, and anything of a credential's form (CREDENTIAL_FORMS), replaced by MARK.
        """
        words = {word for secret in secrets for word in (secret.strip(), *secret.split()) if len(word) >= 8}
        for word in sorted(words, key=len, reverse=True):
            text = text.replace(word, cls.MARK)
        return CREDENTIAL_FORMS.sub(cls.MARK, text)


class PipeReader(threading.Thread):
    """
    Reads one of a command's pipes to its end, in a thread of its own, and keeps what it has read so far. The command's
    end, or its kill, is then waited for in bounded time, and what it said is kept, even while a process it started
    holds the pipe open: Popen.communicate after a kill waits for such a process, and on Windows even closing the pipe
    does. The pipe is closed here, at its end.
    """

    def __init__(self, pipe: IO[bytes]) -> None:
        """
        :param pipe: the pipe, as Popen opened it.
        """
        super().__init__(daemon=True)
        self.pipe = pipe
        self.chunks: List[bytes] = []
        self.lock = threading.Lock()

    def data(self) -> bytes:
        """
        :return: what has been read so far.
        """
        with self.lock:
            return b"".join(self.chunks)

    def run(self) -> None:
        """Reads the pipe until its end, then closes it."""
        with self.pipe:
            while True:
                chunk = self.pipe.read1(65536)
                if not chunk:
                    return
                with self.lock:
                    self.chunks.append(chunk)


class TokenCommand:  # pylint: disable=too-few-public-methods
    """
    token_command, run for one token (see Config.token): with no standard input, for TOKEN_COMMAND_SECONDS at most,
    its two pipes read by PipeReaders.

    Its standard output is the token's, and goes nowhere else: no error carries it, and no error is raised from a
    subprocess exception that holds it. A failure, or a timeout, names the exit code and carries the end of the
    command's standard error, scrubbed (see Redaction). Once the command has exited, or been killed, runnerd waits for
    the rest of its output, and for the killed command to end, TOKEN_KILL_SECONDS at most in all: a process the command
    started may hold its pipes open, and runnerd never waits for that one.
    """

    def __init__(self, argv: List[str]) -> None:
        """
        :param argv: the program and its arguments, as token_command has them.
        """
        self.argv = argv

    def token(self) -> str:
        """
        :return: what the command printed, stripped.
        :raises GitHubError: when the command can't start, exits non-zero, runs out of time and is killed, or exits 0
            while a process it started still holds its standard output open, so that its output may not be whole.
        """
        program = self.argv[0]
        try:
            process = subprocess.Popen(  # pylint: disable=consider-using-with
                self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except OSError as error:
            # Nothing ran: no output to keep out of it.
            raise GitHubError(
                f"could not read the GitHub token: the token command ({program}) could not start: "
                f"{error.strerror or error}"
            ) from error
        readers = [PipeReader(process.stdout), PipeReader(process.stderr)]
        for reader in readers:
            reader.start()
        failure: Optional[str] = None
        try:
            code = process.wait(timeout=TOKEN_COMMAND_SECONDS)
            if code != 0:
                failure = f"exited {code}"
        except subprocess.TimeoutExpired:
            process.kill()
            failure = f"took over {TOKEN_COMMAND_SECONDS} s, and was killed"
        deadline = time.monotonic() + TOKEN_KILL_SECONDS
        if failure is not None and process.returncode is None:
            failure += self._killed(process, deadline)
        for reader in readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        stdout, stderr = (reader.data() for reader in readers)
        if failure is None and readers[0].is_alive():
            failure = "exited 0, but a process it started still holds its output open"
        if failure is not None:
            raise GitHubError(
                f"could not read the GitHub token: the token command ({program}) {failure}{self._said(stderr, stdout)}"
            )
        return stdout.decode("utf-8", errors="replace").strip()

    @staticmethod
    def _killed(process: subprocess.Popen, deadline: float) -> str:
        """
        :param process: the command, killed.
        :param deadline: by when it must have ended, by time.monotonic().
        :return: its exit code, for its error; or that it hadn't ended by the deadline.
        """
        try:
            return f" (exit {process.wait(timeout=max(0.0, deadline - time.monotonic()))})"
        except subprocess.TimeoutExpired:
            return f" (it hadn't ended {TOKEN_KILL_SECONDS} s later)"

    @staticmethod
    def _said(stderr: bytes, stdout: bytes) -> str:
        """
        :param stderr: a failed token command's standard error.
        :param stdout: its standard output, which may hold the token: scrubbed out of the standard error, and never in
            what this returns.
        :return: its standard error's lines, on one line, scrubbed (see Redaction), then cut to their last
            TOKEN_STDERR_CHARACTERS, after a colon; or that it said nothing.
        """
        printed = stdout.decode("utf-8", errors="replace")
        lines = stderr.decode("utf-8", errors="replace").splitlines()
        said = Redaction.scrub(" | ".join(line.strip() for line in lines if line.strip()), [printed])
        if not said:
            return ", with nothing on its standard error"
        if len(said) > TOKEN_STDERR_CHARACTERS:
            said = "..." + said[-TOKEN_STDERR_CHARACTERS:]
        return f": {said}"


class Config:  # pylint: disable=too-many-instance-attributes
    """The host's settings, from a JSON file (see mac.json, windows.json and ec2.json): one attribute per setting."""

    def __init__(self, path: str):
        with open(path, encoding="utf-8") as config_file:
            raw = json.load(config_file)
        here = os.path.dirname(os.path.abspath(path))
        self.org: str = raw["org"]
        # Names the slots, <host>-1 to <host>-<slots>: with an image that carries built slots, the host they were built
        # under.
        self.host: str = raw["host"]
        # Names the runners, <runner_prefix>-<n>-<8 hex>, and no other host's in the organization: LeftoverRunners goes
        # by it. Left out, it's host. A null isn't left out, and is refused below.
        self.runner_prefix: str = raw.get("runner_prefix", self.host)
        self.multipass: str = raw["multipass"]
        self.slots: int = int(raw["slots"])
        self.cpus: int = int(raw.get("cpus", 4))
        self.memory: str = raw.get("memory", "16G")
        self.disk: str = raw.get("disk", "60G")
        self.image: str = raw.get("image", "noble")
        self.cloud_init: str = os.path.join(here, raw.get("cloud_init", "base.yaml"))
        self.labels: List[str] = list(raw["labels"])
        self.runner_group_id: int = int(raw.get("runner_group_id", 1))
        # The program that prints the token, and its arguments: run for every GitHub request (see token()).
        self.token_command: Optional[List[str]] = raw.get("token_command")
        self.token_file: Optional[str] = raw.get("token_file")
        self.require_ac_power: bool = bool(raw.get("require_ac_power", False))
        self.reset: str = raw.get("reset", "snapshot")
        # Windows only: Hyper-V Dynamic Memory for the slots, {"minimum": "2G", "startup": "4G", "maximum": "16G",
        # "buffer": 20}. Absent: each slot holds its fixed `memory` the whole time it runs.
        self.dynamic_memory: Optional[dict] = None
        if raw.get("dynamic_memory"):
            self.dynamic_memory = parse_dynamic_memory(raw["dynamic_memory"])
        # What the pool adds to base.yaml's slots: apt repositories, packages and images to pre-pull. build and a
        # relaunch install them; run doesn't read them otherwise.
        self.contents: SlotContents = SlotContents.from_config(raw)

        if self.slots < 1:
            raise ValueError("slots must be at least 1")
        self._check_runner_prefix("host", self.host)
        self._check_runner_prefix("runner_prefix", self.runner_prefix)
        if not self.labels:
            raise ValueError("labels must name at least one label")
        if self.token_command is not None and not (
            isinstance(self.token_command, list)
            and self.token_command
            and all(isinstance(arg, str) for arg in self.token_command)
            and self.token_command[0]
        ):
            raise ValueError(
                "token_command is a list of strings: the program that prints the token, then its arguments"
            )
        if bool(self.token_command) == bool(self.token_file):
            raise ValueError("set exactly one of token_command and token_file")
        if self.reset not in ("snapshot", "relaunch"):
            raise ValueError("reset is snapshot or relaunch")

    def slot_names(self) -> List[str]:
        """
        :return: the slots' names, <host>-1 to <host>-<slots>.
        """
        return [f"{self.host}-{number}" for number in range(1, self.slots + 1)]

    def token(self) -> str:
        """
        Reads the token every time, so that a rotated one is picked up without a restart: what token_command prints (see
        TokenCommand), or token_file's text.

        :return: the GitHub token.
        :raises GitHubError: when token_command fails or runs out of time, token_file can't be read, or what either
            gives is empty or isn't one token. No such error holds the token, or anything token_command printed.
        """
        if self.token_command:
            token = TokenCommand(self.token_command).token()
        else:
            token = self._token_from_file()
        if not token:
            raise GitHubError("the GitHub token is empty")
        if not TOKEN_FORM.fullmatch(token):
            # Not repeated: it may be the token with something else, a warning on a second line, say.
            raise GitHubError(
                "what was read as the GitHub token isn't a token: it holds whitespace or a character no token has, "
                "such as a second line"
            )
        return token

    def _check_runner_prefix(self, key: str, value: object) -> None:
        """
        Checks a prefix of the runners' names (see RUNNER_PREFIX). host is held to it when runner_prefix names the
        runners, too: the key can then be left out again, and one rule covers both.

        No rule is needed to tell one prefix from another: what follows it in a name, -<n>-<8 hex>, always has two
        dashes, so a name splits in one way only (see LeftoverRunners).

        :param key: host or runner_prefix, for the error.
        :param value: its value.
        :raises ValueError: when the value isn't a string of that form, or the last slot's runner would have a name of
            more than RUNNER_NAME_LENGTH characters.
        """
        longest = RUNNER_NAME_LENGTH - len(f"-{self.slots}-") - RUNNER_SUFFIX_DIGITS
        if not isinstance(value, str) or not RUNNER_PREFIX.fullmatch(value) or len(value) > longest:
            raise ValueError(
                f"{key}: {value!r} isn't a name for this host's runners (letters, digits and ._-, the first a letter "
                f"or digit, {longest} at most with {self.slots} slots)"
            )

    def _token_from_file(self) -> str:
        """
        Reads token_file as UTF-8 text. A file that isn't makes an error that holds nothing of it: UnicodeDecodeError's
        own repr holds the bytes.

        :return: the file's text, stripped.
        :raises GitHubError: when the file can't be read, or isn't UTF-8 text.
        """
        try:
            with open(self.token_file, "rb") as token_file:
                data = token_file.read()
        except OSError as error:
            raise GitHubError(f"could not read the GitHub token: {error}") from error
        try:
            return data.decode("utf-8").strip()
        except UnicodeDecodeError:
            pass
        raise GitHubError(f"could not read the GitHub token: {self.token_file} isn't UTF-8 text")


class GitHub:
    """The three self-hosted runner endpoints runnerd needs, for an organization."""

    def __init__(self, config: Config):
        self.config = config
        # The names of the runners this run has asked GitHub to register (see jit_config()): LeftoverRunners leaves
        # them alone.
        self.registered: Set[str] = set()

    def _request(self, method: str, path: str, body: Optional[dict] = None) -> Tuple[int, Optional[dict]]:
        """
        Calls GitHub's REST API with the token, read for this call.

        An error says the status and GitHub's answer, or the cause, scrubbed of the token and of anything of a
        credential's form (see Redaction), and is raised outside urllib's handlers: their exceptions, which may reflect
        the request's Authorization, are in no traceback.

        :param method: GET, POST or DELETE.
        :param path: the API path, from /orgs.
        :param body: the request's JSON body, if any.
        :return: the status and the answer's JSON (None when it has none); 404 and None for an answer of 404.
        :raises GitHubError: when the token can't be read, GitHub answers anything but success or 404, the request
            fails, or the answer isn't JSON.
        """
        token = self.config.token()
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            API_URL + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": "Bearer " + token,
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "runnerd",
            },
        )
        failure: Optional[str] = None
        code, payload = 0, b""
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                code, payload = response.status, response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return 404, None
            failure = f"{error.code} {self._detail(error)}"
        except (OSError, http.client.HTTPException, ValueError) as error:
            # No network or DNS yet, a timeout, a dropped connection.
            failure = str(error)
        if failure is not None:
            said = Redaction.scrub(failure, [token])[:GITHUB_DETAIL_CHARACTERS]
            raise GitHubError(f"GitHub {method} {path}: {said}")
        try:
            return code, json.loads(payload) if payload else None
        except ValueError:
            # What an answer that isn't JSON holds doesn't go into the error.
            pass
        raise GitHubError(f"GitHub {method} {path}: the answer isn't JSON")

    @staticmethod
    def _detail(error: urllib.error.HTTPError) -> str:
        """
        :param error: GitHub's answer to a failed request.
        :return: its body, as text; nothing if it can't be read.
        """
        try:
            return error.read().decode(errors="replace")
        except (OSError, http.client.HTTPException):
            return ""

    def jit_config(self, name: str) -> Tuple[int, str]:
        """Registers a one-job runner; returns its ID and the encoded configuration run.sh takes."""
        # Before GitHub registers it: a listing of the runners that GitHub answers meanwhile may name it already. Kept
        # when the request fails, too: GitHub may have registered it all the same.
        self.registered.add(name)
        _, body = self._request(
            "POST",
            f"/orgs/{self.config.org}/actions/runners/generate-jitconfig",
            {
                "name": name,
                "runner_group_id": self.config.runner_group_id,
                "labels": self.config.labels,
                "work_folder": "_work",
            },
        )
        return body["runner"]["id"], body["encoded_jit_config"]

    def busy(self, runner_id: int) -> Optional[bool]:
        """Whether the runner is running a job; None when GitHub doesn't know it (404): gone, or hidden from us."""
        code, body = self._request("GET", f"/orgs/{self.config.org}/actions/runners/{runner_id}")
        return None if code == 404 else bool(body["busy"])

    def delete(self, runner_id: int) -> bool:
        """
        Deregisters the runner.

        :return: True when GitHub deleted it; False when it answered 404, which cleanup after a runner has exited
            takes as done, but which may also be a runner the token can't see.
        """
        code, _ = self._request("DELETE", f"/orgs/{self.config.org}/actions/runners/{runner_id}")
        return code != 404

    def runners(self) -> Iterator[dict]:
        """The organization's self-hosted runners, page by page."""
        page = 1
        while True:
            _, body = self._request("GET", f"/orgs/{self.config.org}/actions/runners?per_page=100&page={page}")
            yield from body["runners"]
            if len(body["runners"]) < 100:
                return
            page += 1


class Multipass:
    """The multipass CLI, by its full path."""

    def __init__(self, path: str, recover_slots: Optional[List[str]] = None):
        self.path = path
        # The slots whose VMs Multipass.recover turns off; None: no recovery (only Windows has one).
        self.recover_slots = recover_slots
        # Windows: the slots are Hyper-V VMs, whose settings runnerd adjusts (see no_save_and_resume).
        self.hyperv = False
        # Windows: Hyper-V Dynamic Memory settings in megabytes (Config.dynamic_memory), or None.
        self.dynamic_memory: Optional[dict] = None
        self.timeouts_in_a_row = 0
        # monotonic() counts from boot: 0.0 here would hold off a recovery in the first minutes after one.
        self.last_recovery: Optional[float] = None
        # Set while a recovery runs: there is only ever one.
        self.recovering = False
        self.recovery_lock = threading.Lock()
        # The runners' multipass exec sessions, by slot, which a recovery ends: see recover().
        self.sessions: Dict[str, List[subprocess.Popen]] = {}
        # By slot: held while a session to it starts, and while a recovery turns its VM off (see recover()).
        self.slot_locks: Dict[str, threading.Lock] = {}
        self.sessions_lock = threading.Lock()
        # By slot: the boot ID its VM had when runner() last started a runner in it (see runner_alive()).
        self.boot_ids: Dict[str, str] = {}

    def run(
        self,
        *args: str,
        check: bool = True,
        timeout: int = MULTIPASS_TIMEOUT_SECONDS,
        stdin: bytes = b"",
    ) -> subprocess.CompletedProcess:
        """
        Runs a multipass command, and returns once it's done.

        :param args: the command and its arguments, such as "stop", "mac-1".
        :param check: whether a non-zero exit raises.
        :param timeout: seconds until the command is killed; past it, it counts toward a recovery (see timed_out).
        :param stdin: the command's standard input, as bytes, so that Windows doesn't turn its line endings into CRLF;
            empty by default.
        :return: the finished command, its output decoded.
        :raises MultipassTimeout: when the command times out.
        :raises MultipassError: when the command can't start, or, with check, exits non-zero.
        """
        LOG.debug("multipass %s", " ".join(args))
        try:
            result = subprocess.run([self.path, *args], input=stdin, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as error:
            command = " ".join(args)
            self.timed_out()
            raise MultipassTimeout(f"multipass {command} took over {timeout} s; is multipassd responding?") from error
        except OSError as error:
            raise MultipassError(f"could not run {self.path}: {error}") from error
        with self.recovery_lock:
            self.timeouts_in_a_row = 0
        # Decoded as text mode would, line endings included.
        stdout, stderr = (
            output.decode("utf-8", errors="replace").replace("\r\n", "\n") for output in (result.stdout, result.stderr)
        )
        if check and result.returncode != 0:
            command = " ".join(args)
            raise MultipassError(f"multipass {command} exited {result.returncode}: {stderr.strip()}")
        return subprocess.CompletedProcess(result.args, result.returncode, stdout, stderr)

    def timed_out(self) -> None:
        """
        Counts a timed-out command, and recovers multipassd once enough of them come in a row: not while another
        recovery runs, nor within RECOVER_INTERVAL_SECONDS of the end of the last one.
        """
        with self.recovery_lock:
            self.timeouts_in_a_row += 1
            due = (
                self.recover_slots is not None
                and not self.recovering
                and self.timeouts_in_a_row >= RECOVER_AFTER_TIMEOUTS
                and (self.last_recovery is None or time.monotonic() - self.last_recovery >= RECOVER_INTERVAL_SECONDS)
            )
            if not due:
                return
            self.timeouts_in_a_row = 0
            self.recovering = True
        self._recover_and_record()

    def recover(self) -> None:
        """
        Windows: brings multipassd back after it stopped answering.

        Hyper-V moves its Default Switch to a new subnet now and then. The running slots keep their addresses on the
        old one, multipassd waits for their SSH forever, and every multipass command hangs; restarting the service
        alone doesn't help, because it starts by waiting for the same slots. So: kill multipassd, turn the slots' VMs
        off in Hyper-V, start the service again, and wait for it to answer. Each slot whose VM is off then restores and
        boots it, and the VM takes an address on the switch's current subnet; a job that was running in it is lost.
        """
        LOG.warning("multipass is not answering: restarting multipassd with the slots' VMs turned off")
        # Three steps, so that a step that hangs or fails can't lose what the ones before it did: in particular, the
        # VMs confirmed off still count, and the sessions still end, when the service doesn't start.
        ended = self.powershell("Get-Process -Name multipassd -ErrorAction SilentlyContinue | Stop-Process -Force", 60)
        if ended.returncode != 0:
            # Turning the VMs off still helps: carry on.
            LOG.error("ending multipassd failed (exit %s): %s", ended.returncode, ended.stderr.strip())
        # One VM at a time, with its slot's lock held, so that no session to it starts while it's turned off: every
        # session to it then started before the turn-off, and is ended after it. A runner's multipass exec session
        # doesn't end on its own when its VM is turned off, so its slot would wait on it forever. Ending it decides
        # nothing about the runner: the slot then asks the VM, as it is by then, whether the runner still runs (see
        # Slot._runner_still_runs), and follows it again if it does. A session that starts after the turn-off is to
        # the VM as it is then: multipass exec even starts a stopped instance.
        unconfirmed = []
        for name in self.recover_slots:
            with self._slot_lock(name):
                with self.sessions_lock:
                    sessions = self.sessions.pop(name, [])
                if not self._turn_off(name):
                    unconfirmed.append(name)
                for session in sessions:
                    if session.poll() is None:
                        session.kill()
        if unconfirmed:
            LOG.warning("%s not confirmed off", ", ".join(unconfirmed))
        started = self.powershell("Start-Service -Name Multipass", 120)
        if started.returncode != 0:
            # The next timeouts bring the next recovery, RECOVER_INTERVAL_SECONDS from now.
            LOG.error("restarting multipassd failed (exit %s): %s", started.returncode, started.stderr.strip())
            return
        # Not through run(): a timeout here must not count toward another recovery.
        deadline = time.monotonic() + RECOVER_WAIT_SECONDS
        while time.monotonic() < deadline:
            try:
                answer = subprocess.run(
                    [self.path, "list"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=30,
                    check=False,
                )
                if answer.returncode == 0:
                    LOG.info("multipassd answers again")
                    return
            except subprocess.TimeoutExpired:
                LOG.info("multipassd doesn't answer yet")
            time.sleep(RECOVER_POLL_SECONDS)
        LOG.error("multipassd still doesn't answer after the restart")

    def recover_if_not_answering(self) -> None:
        """
        Windows, at startup, before any slot's first multipass command: one multipass list, which gets
        STARTUP_CHECK_SECONDS, and a recovery at once (see recover()) if multipassd doesn't answer in that time.
        Otherwise the slots' first commands would each wait MULTIPASS_TIMEOUT_SECONDS, one slot after another (they
        take turns at LIFECYCLE), before RECOVER_AFTER_TIMEOUTS of them brought the recovery.

        A list that fails rather than hangs is an answer, and a multipass that can't run isn't for a recovery to mend:
        both are logged, and the slots retry as they would without the check. A recovery that doesn't bring multipassd
        back is logged too; the slots' timeouts bring the next one, RECOVER_INTERVAL_SECONDS after it.
        """
        LOG.debug("multipass list --format json")
        try:
            # Not through run(): this timeout is acted on here, not counted toward a later recovery.
            result = subprocess.run(
                [self.path, "list", "--format", "json"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=STARTUP_CHECK_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            LOG.warning("multipass list took over %d s at startup", STARTUP_CHECK_SECONDS)
        except OSError as error:
            LOG.warning("could not run %s at startup: %s", self.path, error)
            return
        else:
            if result.returncode != 0:
                LOG.warning("multipass list exited %d at startup: %s", result.returncode, result.stderr.strip())
            return
        with self.recovery_lock:
            self.timeouts_in_a_row = 0
            self.recovering = True
        self._recover_and_record()

    @staticmethod
    def powershell(script: str, timeout: int) -> subprocess.CompletedProcess:
        """
        Windows: runs a PowerShell script.

        :param script: the script.
        :param timeout: seconds until it's killed.
        :return: the finished script, its output decoded. One that timed out or couldn't start has exit code None, the
            output it gave until then, and what happened as its standard error.
        """
        argv = [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script]
        try:
            return subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            # The output until then: bytes on POSIX even in text mode, str on Windows.
            output = error.stdout.decode(errors="replace") if isinstance(error.stdout, bytes) else error.stdout or ""
            return subprocess.CompletedProcess(argv, None, output, f"took over {timeout} s")
        except OSError as error:
            return subprocess.CompletedProcess(argv, None, "", f"could not run PowerShell: {error}")

    def _turn_off(self, name: str) -> bool:
        """
        Windows: turns the slot's VM off in Hyper-V, if it isn't off already.

        Get-VM's and Stop-VM's errors don't stop PowerShell by default, so its exit code alone wouldn't say: the
        script prints "off" only once Get-VM says the VM is Off.

        :param name: the slot.
        :return: True once Hyper-V says the VM is Off, even if PowerShell then hung or failed; False when the VM
            couldn't be turned off or asked, which is logged.
        """
        script = (
            "$ErrorActionPreference = 'Stop'; "
            f"if ((Get-VM -Name '{name}').State -ne 'Off') {{ Stop-VM -Name '{name}' -TurnOff -Force }}; "
            f"if ((Get-VM -Name '{name}').State -eq 'Off') {{ 'off' }} else {{ throw '{name} is not off' }}"
        )
        result = self.powershell(script, 120)
        if "off" in result.stdout.split():
            return True
        LOG.warning("[%s] turning its VM off failed (exit %s): %s", name, result.returncode, result.stderr.strip())
        return False

    def hyperv_state(self, name: str) -> str:
        """
        Windows: the slot's VM's state as Hyper-V has it, for when multipass can't say (Unknown, say).

        :param name: the slot.
        :return: Off, Running, Saved, Paused, ...
        :raises MultipassError: when PowerShell can't say.
        """
        result = self.powershell(f"(Get-VM -Name '{name}' -ErrorAction Stop).State", 60)
        state = result.stdout.strip()
        if result.returncode != 0 or not state:
            raise MultipassError(f"Hyper-V can't say how {name} is (exit {result.returncode}): {result.stderr.strip()}")
        return state

    def states(self, timeout: int = MULTIPASS_TIMEOUT_SECONDS) -> Dict[str, str]:
        """
        Every instance's state, by name, from multipass list.

        Not multipass info: when info fails, its exit code doesn't tell a missing instance from a multipassd that
        didn't answer, and runnerd must not take the one for the other. list fails only in the second case.

        :param timeout: seconds until multipass list is killed.
        :return: the state (Running, Stopped, Unknown, ...) of each instance there is.
        :raises MultipassError: when multipass fails, times out, or prints something that isn't its JSON list: an
            instance missing from a list runnerd can't fully read may well exist.
        """
        result = self.run("list", "--format", "json", timeout=timeout)
        try:
            instances = json.loads(result.stdout)["list"]
        except (ValueError, KeyError, TypeError) as error:
            raise MultipassError(f"multipass list --format json printed something unexpected: {error!r}") from error
        if not isinstance(instances, list) or not all(
            isinstance(instance, dict)
            and isinstance(instance.get("name"), str)
            and isinstance(instance.get("state"), str)
            for instance in instances
        ):
            raise MultipassError(
                f"multipass list --format json printed something unexpected: {result.stdout.strip()[:200]!r}"
            )
        return {instance["name"]: instance["state"] for instance in instances}

    def state(self, name: str, timeout: int = MULTIPASS_TIMEOUT_SECONDS) -> Optional[str]:
        """
        The instance's state.

        :param name: the instance.
        :param timeout: seconds until multipass list is killed.
        :return: its state (Running, Stopped, ...), or None when there is no such instance.
        :raises MultipassError: when multipass can't say (see states()).
        """
        return self.states(timeout).get(name)

    def launch(self, name: str, config: Config, budget: Optional[int] = None) -> None:
        """
        Launches a slot from the config's cloud-init file, and waits until base.yaml's setup has finished in it.

        Without a budget, multipass launch gets LAUNCH_TIMEOUT_SECONDS, and cloud-init as long again after it. With one
        (build, on Linux), the launch, cloud-init's status --wait and the ready check share it: multipass launch is
        killed when it runs out, and told to give up LAUNCH_REPORT_SECONDS before; the two steps after it get what is
        left, at least LAUNCH_STEP_SECONDS each. The whole then ends within budget + 2 * LAUNCH_STEP_SECONDS.

        :param name: the slot.
        :param config: its image, size and cloud-init file.
        :param budget: seconds for the launch, cloud-init and the ready check together; None for the bounds above.
        :raises MultipassTimeout: when a step runs out of time, or multipass's own --timeout does: the launch hung.
        :raises MultipassError: when the launch or cloud-init fails, or the slot isn't ready after it.
        """
        started = time.monotonic()
        if budget is None:
            # Booting several slots at once can take Multipass well past the 120 s other commands get: wait as long as
            # it does, and a little more.
            told, killed_at = LAUNCH_TIMEOUT_SECONDS, LAUNCH_TIMEOUT_SECONDS + 60
        else:
            told, killed_at = budget - LAUNCH_REPORT_SECONDS, budget
        try:
            self.run(
                "launch",
                config.image,
                "--name",
                name,
                "--cpus",
                str(config.cpus),
                "--memory",
                config.memory,
                "--disk",
                config.disk,
                "--cloud-init",
                config.cloud_init,
                "--timeout",
                str(told),
                timeout=killed_at,
            )
        except MultipassError as error:
            if not isinstance(error, MultipassTimeout) and LAUNCH_TIMED_OUT.search(str(error)):
                raise MultipassTimeout(str(error)) from error
            raise
        # launch returns once the instance is up; cloud-init's runcmd may still be running. status --wait exits 2
        # when cloud-init finished with recoverable errors (a deprecated key, say); the ready marker is what counts.
        result = self.run(
            "exec",
            name,
            "--",
            "cloud-init",
            "status",
            "--wait",
            check=False,
            timeout=self._time_left(started, budget, 1800),
        )
        if result.returncode not in (0, 2):
            raise MultipassError(
                f"cloud-init failed in {name} (exit {result.returncode}); its log: "
                f"multipass exec {name} -- sudo tail -n 50 /var/log/cloud-init-output.log"
            )
        self.check_ready(name, timeout=self._time_left(started, budget, MULTIPASS_TIMEOUT_SECONDS))

    def check_ready(self, name: str, timeout: int = MULTIPASS_TIMEOUT_SECONDS) -> None:
        """
        Checks that base.yaml's setup finished in the slot: it writes READY_MARKER last.

        :param name: the slot.
        :param timeout: seconds until the check is killed.
        :raises MultipassError: when the marker isn't there, or the slot can't be asked.
        """
        if self.run("exec", name, "--", "test", "-f", READY_MARKER, check=False, timeout=timeout).returncode != 0:
            raise MultipassError(
                f"{name} has no {READY_MARKER}: base.yaml's setup didn't finish; its log: "
                f"multipass exec {name} -- sudo tail -n 50 /var/log/cloud-init-output.log"
            )

    def stop(self, name: str, discard: bool = False) -> None:
        """
        Stops the instance, if it exists and isn't stopped already.

        Multipass stops only a Running instance gracefully; it refuses one that is Unknown, Suspended or Starting, as
        a multipassd recovery can leave them. multipass stop --force stops those. It's for when what the slot holds
        doesn't matter any more:

        :param name: the instance.
        :param discard: True when the slot is restored before it serves again (reset, park, the end of run): then
            an instance that isn't Running, or a Running one whose graceful stop fails, is forced off. False before a
            snapshot (build), which must be of a clean shutdown: then those raise.
        :raises MultipassError: when the instance can't be stopped.
        """
        state = self.state(name)
        if state in (None, "Stopped"):
            return
        if state == "Running":
            try:
                self.run("stop", name, timeout=STOP_TIMEOUT_SECONDS)
                return
            except MultipassError:
                if not discard:
                    raise
                LOG.warning("[%s] didn't stop gracefully: forcing it off", name)
        elif not discard:
            raise MultipassError(f"{name} is {state}: multipass stops only a Running instance gracefully")
        else:
            LOG.warning("[%s] is %s, which multipass doesn't stop gracefully: forcing it off", name, state)
        self.run("stop", "--force", name, timeout=STOP_TIMEOUT_SECONDS)

    def start(self, name: str) -> None:
        """
        Boots the instance.

        :param name: the instance.
        :raises MultipassError: when it doesn't start.
        """
        self.run("start", name, timeout=600)

    def snapshot(self, name: str, timeout: int = SNAPSHOT_TIMEOUT_SECONDS) -> None:
        """
        Takes the instance's clean snapshot, which reset() restores before every job. The instance must be stopped.

        :param name: the instance.
        :param timeout: seconds until multipass snapshot is killed.
        :raises MultipassError: when the snapshot fails.
        """
        self.run("snapshot", name, "--name", SNAPSHOT, timeout=timeout)

    def configure_hyperv(self, name: str) -> None:
        """
        Windows: the slot's Hyper-V settings that Multipass doesn't manage. Set after every restore, because a
        snapshot can bring back the settings it was taken with; the VM must be off. A failure is logged, not raised:
        the slot still works.

        - No save and resume. Hyper-V's defaults save a running VM when Windows shuts down and resume it at boot.
          Slots resumed that way have come back with no network: Hyper-V's Default Switch stopped giving out
          addresses until the next boot with no VMs to resume. A slot is turned off at shutdown instead and isn't
          started at boot; runnerd boots it.
        - Dynamic Memory, when the config asks for it: the slot starts with `startup` and Hyper-V adds memory as the
          job needs it, up to `maximum`, and takes back what it doesn't use, down to `minimum`.
        """
        commands = [f"Set-VM -Name '{name}' -AutomaticStopAction TurnOff -AutomaticStartAction Nothing"]
        if self.dynamic_memory:
            memory = dict(self.dynamic_memory)
            commands.append(
                f"Set-VMMemory -VMName '{name}' -DynamicMemoryEnabled $true -StartupBytes {memory['startup']}MB "
                f"-MinimumBytes {memory['minimum']}MB -MaximumBytes {memory['maximum']}MB -Buffer {memory['buffer']}"
            )
        script = "$ErrorActionPreference = 'Stop'; " + "; ".join(commands)
        try:
            result = subprocess.run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=60,
                check=False,
            )
            if result.returncode != 0:
                LOG.warning(
                    "[%s] configuring Hyper-V failed (exit %d): %s", name, result.returncode, result.stderr.strip()
                )
        except subprocess.TimeoutExpired:
            LOG.warning("[%s] configuring Hyper-V took over 60 s", name)
        except OSError as error:
            LOG.warning("[%s] could not run PowerShell to configure Hyper-V: %s", name, error)

    def restore(self, name: str) -> None:
        """
        Restores the instance to its clean snapshot, discarding everything since. The instance must be stopped.

        :param name: the instance.
        :raises MultipassError: when the restore fails.
        """
        self.run("restore", f"{name}.{SNAPSHOT}", "--destructive", timeout=600)

    def delete(self, name: str) -> None:
        """
        Deletes and purges the instance, if it exists.

        :param name: the instance.
        :raises MultipassError: when multipass can't say whether it exists, or can't delete it.
        """
        if self.state(name) is not None:
            self.run("delete", "--purge", name, timeout=600)

    def runner(self, name: str, jit_config: str) -> subprocess.Popen:
        """
        Starts the runner in the slot, in a session that normally ends when the runner does. Never logs the JIT
        configuration.

        The runner doesn't write to this session directly: RUNNER_SCRIPT puts its output in a file and follows the
        file until the runner exits. A process a job leaves behind inherits the file, not the session, so it can't
        hold the session open after the runner has gone. The session can still drop while the runner runs, though:
        see runner_alive() and follow().

        The slot's boot ID is read first, and kept for runner_alive(). The script starts the runner only in that boot:
        a slot that boots before the session starts (a recovery can turn it off, and multipass exec start it again)
        doesn't run one that runner_alive() would take for gone.

        :param name: the slot.
        :param jit_config: the runner's encoded just-in-time configuration.
        :return: the session, whose output is the runner's.
        :raises MultipassError: when the slot's boot ID can't be read, the script can't be transferred, or multipass
            can't start.
        """
        self.boot_ids.pop(name, None)
        boot_id = self.boot_id(name)
        # multipass exec on Windows never closes the remote end's standard input, so nothing here relies on it: the
        # script goes in with multipass transfer, which reads it from its own standard input ("-"). No file on the
        # host holds it, so there's nothing to remove afterwards.
        self.run("transfer", "-", f"{name}:{RUNNER_SCRIPT_PATH}", timeout=60, stdin=RUNNER_SCRIPT.encode())
        self.boot_ids[name] = boot_id
        return self._session(name, "run", jit_config, boot_id)

    def boot_id(self, name: str) -> str:
        """
        The ID of the boot the slot's VM is in: the kernel picks a new one at random every boot. Read as multipass
        exec's default user, not through RUNNER_SCRIPT, which a boot removes with the rest of /tmp.

        :param name: the slot.
        :return: the boot ID.
        :raises MultipassError: when the slot can't be asked, or answers anything but a boot ID.
        """
        answer = self.run("exec", name, "--", "cat", BOOT_ID_PATH).stdout.strip()
        if not BOOT_ID.fullmatch(answer):
            raise MultipassError(f"asked for {name}'s boot ID, the slot answered {answer!r}")
        return answer

    def follow(self, name: str) -> subprocess.Popen:
        """
        Follows the runner that runner() started in the slot again, in a new session that ends when the runner does.

        For when runner()'s session ended while the runner still runs (see runner_alive()): its job goes on.

        :param name: the slot.
        :return: the session, whose output is the runner's from now on.
        :raises MultipassError: when multipass can't start.
        """
        return self._session(name, "follow")

    def runner_alive(self, name: str) -> bool:
        """
        Whether the runner that runner() started in the slot still runs.

        A slot whose VM has booted since runner() started the runner has a new boot ID, and no runner: nothing starts
        one at boot. That is the answer, whatever brought the VM back up; the script isn't asked, as the boot took it
        from /tmp. In the same boot, the script's alive mode answers. It answers with a word, not an exit code: a
        failed multipass exec mustn't read as either answer. Without a boot ID from runner(), only the script is asked.

        :param name: the slot.
        :return: True while the runner runs, False once it has exited or the VM has booted since it started.
        :raises MultipassError: when the slot can't be asked, or answers anything else.
        """
        started_in = self.boot_ids.get(name)
        if started_in is not None:
            booted = self.boot_id(name)
            if booted != started_in:
                LOG.warning(
                    "[%s] has booted since its runner started (boot %s, now %s): the runner is gone",
                    name,
                    started_in,
                    booted,
                )
                return False
        result = self.run("exec", name, "--", "sudo", "-u", "runner", "-H", "bash", RUNNER_SCRIPT_PATH, "alive")
        answer = result.stdout.strip()
        if answer not in ("alive", "gone"):
            raise MultipassError(f"asked whether {name}'s runner still runs, the slot answered {answer!r}")
        return answer == "alive"

    def _session(self, name: str, *args: str) -> subprocess.Popen:
        """
        Runs RUNNER_SCRIPT in the slot as the runner user, in a multipass exec session that recover() can end.

        :param name: the slot.
        :param args: the script's mode and its arguments.
        :return: the session, with the script's output, standard error included, as text.
        :raises MultipassError: when multipass can't start.
        """
        # Not while a recovery turns the slot's VM off: see recover().
        with self._slot_lock(name):
            try:
                session = subprocess.Popen(  # pylint: disable=consider-using-with
                    [self.path, "exec", name, "--", "sudo", "-u", "runner", "-H", "bash", RUNNER_SCRIPT_PATH, *args],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except OSError as error:
                raise MultipassError(f"could not run {self.path}: {error}") from error
            with self.sessions_lock:
                running = [other for other in self.sessions.get(name, []) if other.poll() is None]
                self.sessions[name] = running + [session]
        return session

    def _recover_and_record(self) -> None:
        """
        Runs recover(), which the caller has marked as running (recovering, under recovery_lock), and records when it
        ended, from which RECOVER_INTERVAL_SECONDS counts.
        """
        try:
            self.recover()
        finally:
            with self.recovery_lock:
                self.recovering = False
                self.last_recovery = time.monotonic()

    def _slot_lock(self, name: str) -> threading.Lock:
        """
        :param name: the slot.
        :return: the lock that keeps a session to the slot from starting while a recovery turns its VM off.
        """
        with self.sessions_lock:
            return self.slot_locks.setdefault(name, threading.Lock())

    @staticmethod
    def _time_left(started: float, budget: Optional[int], default: int) -> int:
        """
        The timeout of a step after multipass launch (see launch()).

        :param started: when the launch started, by time.monotonic().
        :param budget: the launch's budget, or None.
        :param default: the step's timeout without a budget.
        :return: default without a budget; with one, the seconds left of it, at least LAUNCH_STEP_SECONDS.
        """
        if budget is None:
            return default
        return max(LAUNCH_STEP_SECONDS, int(started + budget - time.monotonic()))


class ShippedRule(NamedTuple):
    """One of the slots' firewall rules: as its file has it, and as nft lists it in JSON (the rule's "expr")."""

    text: str
    expr: List[dict]


class ShippedChain(NamedTuple):
    """
    A chain of the slots' firewall rules: its hook's priority, and its rules in order. Each place holds the rules that
    may be there: one, or, for the rule between slots, either file's (by the bridge's name, or by the ports' names).
    """

    priority: int
    rules: List[Tuple[ShippedRule, ...]]


class SlotRules:
    """
    Linux: the host's firewall rules for the slots, two nftables tables (linux/slots.nft, and slots-bridge-name.nft or
    slots-bridge-ports.nft) that keep a slot off the host, the host's network and the other slots.
    runnerd-slot-rules.service loads them at boot, before Multipass starts. runnerd doesn't load them: it checks that
    they are loaded, before any slot starts (see run()).

    Loaded means that nft lists, for each of the two tables, what its file defines:

    - the table, with no flags: a dormant table has them, and filters nothing;
    - in the inet table, the set private: an interval set of IPv4 addresses that holds SLOT_RULES_PRIVATE, no less
      and no more;
    - each chain: a filter chain on the hook it is named after, with the file's priority and policy;
    - in each chain, the file's rules and no others, in the file's order, match for match and verdict for verdict.
      The rule between slots may be either file's.

    So rules that are partly there, or there and switched off, aren't taken for the rules: an emptied set, a rule for
    another interface, an accept put before a drop. Handles differ from load to load and aren't compared. Neither is
    what else the table may hold (another chain, a rule's comment), which can't undo a drop.

    The check reads the kernel's ruleset as nft lists it in JSON (nft --json list ruleset). That takes root, and an
    nft built with JSON, as Ubuntu's is. It knows a rule as nftables 1.0.9, Ubuntu 24.04's, lists it. An nft that
    lists a rule otherwise fails the check, which names the rule: runnerd doesn't pass rules it can't read.
    """

    def __init__(self, nft: str = NFT):
        """
        :param nft: nft's full path.
        """
        self.nft = nft

    def check(self) -> None:
        """
        Checks that the slots' rules are loaded as they ship.

        :raises SlotRulesError: when a table, the set, a chain or a rule is missing or differs from its file, naming
            each; or when nft can't run, fails, takes over NFT_SECONDS, or prints anything but a ruleset in JSON.
        """
        differences = self._differences(self._ruleset())
        if differences:
            raise SlotRulesError(f"the slots' firewall rules aren't loaded as they ship: {'; '.join(differences)}")

    @classmethod
    def shipped(cls) -> Dict[str, Dict[str, ShippedChain]]:
        """
        :return: by family and chain, the chains that the rules' files (linux/*.nft) load into the table
            SLOT_RULES_TABLE, each with its rules.
        """
        slot = cls._meta("iifname", "mpqemubr*")
        accept, drop = {"accept": None}, {"drop": None}
        established = {"match": {"op": "in", "left": {"ct": {"key": "state"}}, "right": ["established", "related"]}}
        through_the_host = [
            ShippedRule(
                'iifname "mpqemubr*" ip daddr @private drop', [slot, cls._payload("ip", "daddr", "@private"), drop]
            ),
            ShippedRule('iifname "mpqemubr*" meta nfproto ipv6 drop', [slot, cls._meta("nfproto", "ipv6"), drop]),
        ]
        to_the_host = [
            ShippedRule('iifname "mpqemubr*" ct state established,related accept', [slot, established, accept]),
            ShippedRule(
                'iifname "mpqemubr*" udp dport { 53, 67 } accept',
                [slot, cls._payload("udp", "dport", {"set": [53, 67]}), accept],
            ),
            ShippedRule('iifname "mpqemubr*" tcp dport 53 accept', [slot, cls._payload("tcp", "dport", 53), accept]),
            ShippedRule('iifname "mpqemubr*" drop', [slot, drop]),
        ]
        between_slots = (
            ShippedRule('meta ibrname "mpqemubr*" drop', [cls._meta("ibrname", "mpqemubr*"), drop]),
            ShippedRule(
                'iifname "tap-*" oifname "tap-*" drop',
                [cls._meta("iifname", "tap-*"), cls._meta("oifname", "tap-*"), drop],
            ),
        )
        return {
            "inet": {
                "forward": ShippedChain(-10, [(rule,) for rule in through_the_host]),
                "input": ShippedChain(-10, [(rule,) for rule in to_the_host]),
            },
            "bridge": {"forward": ShippedChain(0, [between_slots])},
        }

    @classmethod
    def _differences(cls, ruleset: List[dict]) -> List[str]:
        """
        :param ruleset: the ruleset's objects, as nft lists them in JSON: each a dict with one key, its kind.
        :return: where the two tables differ from what their files define, a phrase each; none when the rules are
            loaded as they ship.
        """
        differences: List[str] = []
        for family, chains in cls.shipped().items():
            # This table's objects, by kind, in nft's order, without their handles.
            listed: Dict[str, List[dict]] = {}
            for item in ruleset:
                for kind, found in item.items():
                    table = found.get("name" if kind == "table" else "table") if isinstance(found, dict) else None
                    if table == SLOT_RULES_TABLE and found.get("family") == family:
                        listed.setdefault(kind, []).append({key: found[key] for key in found if key != "handle"})
            differences += cls._table_differences(family, chains, listed)
        return differences

    @staticmethod
    def _meta(key: str, value: str) -> dict:
        """
        :param key: what of a packet's metadata is matched: iifname, say.
        :param value: what it must be.
        :return: the match, as nft lists it in JSON.
        """
        return {"match": {"op": "==", "left": {"meta": {"key": key}}, "right": value}}

    @staticmethod
    def _payload(protocol: str, field: str, value: object) -> dict:
        """
        :param protocol: the header that is matched: ip, udp or tcp.
        :param field: the header's field: daddr, dport.
        :param value: what it must be.
        :return: the match, as nft lists it in JSON.
        """
        return {"match": {"op": "==", "left": {"payload": {"protocol": protocol, "field": field}}, "right": value}}

    @staticmethod
    def _rule_differences(chain: str, shipped: ShippedChain, listed: List[object]) -> List[str]:
        """
        :param chain: the chain, as the phrases name it.
        :param shipped: the chain as its file defines it.
        :param listed: the "expr" of each of the chain's rules, in nft's order.
        :return: the first place where the chain's rules differ from the file's, as a phrase; nothing when they don't.
        """
        for number, either in enumerate(shipped.rules, start=1):
            texts = " or ".join(f"`{rule.text}`" for rule in either)
            if number > len(listed):
                return [f"{chain} lacks its rule {number}, {texts}"]
            if listed[number - 1] not in [rule.expr for rule in either]:
                return [f"{chain}: its rule {number} isn't {texts}"]
        if len(listed) > len(shipped.rules):
            return [f"{chain} has {len(listed)} rules, where its file has {len(shipped.rules)}"]
        return []

    @staticmethod
    def _set_differences(where: str, sets: List[dict]) -> List[str]:
        """
        :param where: the inet table, as the phrases name it.
        :param sets: the table's sets, as nft lists them, without their handles.
        :return: where the set private differs from the file's, a phrase each; nothing when it doesn't.
        """
        found = [dict(listed) for listed in sets if listed.get("name") == "private"]
        if not found:
            return [f"no set private in {where}"]
        # A set that holds nothing is listed without elements.
        elements = found[0].pop("elem", [])
        wanted = {"family": "inet", "table": SLOT_RULES_TABLE, "name": "private", "type": "ipv4_addr"}
        if found != [dict(wanted, flags=["interval"])] or not isinstance(elements, list):
            return [f"set private in {where} isn't `type ipv4_addr; flags interval`"]
        held = []
        for element in elements:
            prefix = element.get("prefix") if isinstance(element, dict) else None
            if isinstance(prefix, dict):
                held.append(f"{prefix.get('addr')}/{prefix.get('len')}")
            else:
                held.append(element if isinstance(element, str) else json.dumps(element))
        lacks = [prefix for prefix in SLOT_RULES_PRIVATE if prefix not in held]
        others = [prefix for prefix in held if prefix not in SLOT_RULES_PRIVATE]
        differences = []
        if lacks:
            differences.append(f"set private in {where} lacks {', '.join(lacks)}")
        if others:
            differences.append(f"set private in {where} also holds {', '.join(others)}")
        return differences

    @classmethod
    def _table_differences(
        cls, family: str, chains: Dict[str, ShippedChain], listed: Dict[str, List[dict]]
    ) -> List[str]:
        """
        :param family: the table's family: inet or bridge.
        :param chains: the table's chains as its file defines them.
        :param listed: the table's objects as nft lists them, by kind, without their handles.
        :return: where the table differs from what its file defines, a phrase each; nothing when it doesn't.
        """
        where = f"table {family} {SLOT_RULES_TABLE}"
        tables = listed.get("table", [])
        if not tables:
            return [f"no {where}"]
        if tables != [{"family": family, "name": SLOT_RULES_TABLE}]:
            # nftables 1.0.9 lists a dormant table's flags, but not by that name.
            if "flags" in tables[0]:
                return [f"{where} has flags, as a dormant table does: its file sets none"]
            return [f"{where} isn't as its file defines it: nft lists {json.dumps(tables)[:200]}"]
        differences = cls._set_differences(where, listed.get("set", [])) if family == "inet" else []
        rules: Dict[str, List[object]] = {}
        for rule in listed.get("rule", []):
            rules.setdefault(str(rule.get("chain")), []).append(rule.get("expr"))
        for name, shipped in chains.items():
            wanted = {"family": family, "table": SLOT_RULES_TABLE, "name": name, "type": "filter", "hook": name}
            wanted.update(prio=shipped.priority, policy="accept")
            found = [chain for chain in listed.get("chain", []) if chain.get("name") == name]
            if not found:
                differences.append(f"no chain {name} in {where}")
            elif found != [wanted]:
                header = f"type filter hook {name} priority {shipped.priority}; policy accept;"
                differences.append(f"chain {name} in {where} isn't `{header}`")
            else:
                differences += cls._rule_differences(f"chain {name} in {where}", shipped, rules.get(name, []))
        return differences

    def _ruleset(self) -> List[dict]:
        """
        :return: the objects of the kernel's ruleset (tables, chains, rules, ...), as nft lists them in JSON.
        :raises SlotRulesError: when nft can't say.
        """
        argv = [self.nft, "--json", "list", "ruleset"]
        command = "nft --json list ruleset"
        failure = "can't check the slots' firewall rules"
        LOG.debug("%s", " ".join(argv))
        try:
            result = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=NFT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise SlotRulesError(f"{failure}: {command} took over {NFT_SECONDS} s") from error
        except OSError as error:
            raise SlotRulesError(f"{failure}: could not run {self.nft}: {error}") from error
        if result.returncode != 0:
            raise SlotRulesError(f"{failure}: {command} exited {result.returncode}: {result.stderr.strip()}")
        try:
            objects = json.loads(result.stdout)["nftables"]
        except (ValueError, KeyError, TypeError) as error:
            raise SlotRulesError(f"{failure}: {command} printed something unexpected: {error!r}") from error
        if not isinstance(objects, list) or not all(isinstance(item, dict) for item in objects):
            raise SlotRulesError(f"{failure}: {command} printed something unexpected: {result.stdout.strip()[:200]!r}")
        return objects


def on_ac_power() -> bool:
    """
    macOS: whether the Mac draws from AC power. Elsewhere, always True.

    When pmset doesn't answer within 30 s, or can't run, it's taken for AC: no slot is parked, nor runner released, on
    a guess.
    """
    if sys.platform != "darwin":
        return True
    try:
        result = subprocess.run(
            ["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, check=False, timeout=30
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        LOG.warning("could not ask pmset for the power source (%s): taking it for AC power", error)
        return True
    first_line = result.stdout.splitlines()[0] if result.stdout else ""
    # "Now drawing from 'AC Power'" or "Now drawing from 'Battery Power'"; a Mac with no battery reports AC.
    return "Battery Power" not in first_line


class LeftoverRunners:
    """
    This host's runners from an earlier run (<runner_prefix>-<n>-<8 hex>, <n> the slot's number), which a run that was
    stopped at once, crashed or lost power left registered, online or offline: their removal, in rounds (see watch()).

    A runner with another prefix is another host's, whatever its slots are called: hosts booted from one image have the
    same host, and slots of the same names. No prefix matches another's runners, one that begins with it included: <n>
    has no dash, so a name's prefix is all that comes before its last two dashes.

    One that GitHub doesn't report busy is removed at once, so that no job reaches it before its slot is restored. A
    busy one is removed once its slot has been restored, which ends every runner in it, or once GitHub no longer
    reports it busy. GitHub can refuse to remove a runner it still reports busy (it answers 422), even after its slot
    is restored: that runner is tried again in the next round. Once every leftover found is removed, GitHub is asked
    again, and the removal is done when a listing finds none: a runner deleted elsewhere while GitHub pages through the
    list can shift a leftover out of the listing. A runner this run registered (GitHub.registered) is never a leftover.
    """

    def __init__(self, config: Config, github: GitHub):
        self.github = github
        self.host = config.host
        # The slot's number is the first group.
        self.pattern = re.compile(f"{re.escape(config.runner_prefix)}-(\\d+)-[0-9a-f]{{{RUNNER_SUFFIX_DIGITS}}}")
        # The leftovers not removed yet, by ID: their name, slot, and whether GitHub's listing said they were busy
        # (until the first round has used that). None until GitHub has listed them.
        self.pending: Optional[Dict[int, dict]] = None
        # The IDs of the leftovers removed, or found gone: a listing that still names one isn't a new leftover.
        self.removed: Set[int] = set()
        # The slots restored since runnerd started: no runner from before runs in them.
        self.restored_slots: Set[str] = set()
        self.lock = threading.Lock()
        # Set by restored(): watch()'s next round comes at once.
        self.wake = threading.Event()

    def remove(self) -> bool:
        """
        One round: removes each leftover that may go. When none is pending (at the start, and once every one found is
        removed), GitHub lists them first: the round is the last one when that listing finds none. A GitHub call that
        fails is logged, and what it was for waits for the next round.

        :return: True once a listing has found no leftover; False while some wait, or GitHub couldn't list them.
        """
        while True:
            if not self.pending:
                try:
                    self.pending = self._list()
                except GitHubError as error:
                    LOG.warning("could not list leftover runners (%s): trying again in %d s", error, RETRY_SECONDS)
                    return False
                if not self.pending:
                    return True
            # Each listing names only leftovers not in removed, and this removes each one or keeps it pending: the
            # loop ends.
            for runner_id, runner in sorted(self.pending.items()):
                try:
                    if self._remove_one(runner_id, runner):
                        del self.pending[runner_id]
                        self.removed.add(runner_id)
                except GitHubError as error:
                    LOG.warning(
                        "could not remove leftover runner %s (runner %d): %s; trying again in %d s",
                        runner["name"],
                        runner_id,
                        error,
                        RETRY_SECONDS,
                    )
            if self.pending:
                return False

    def restored(self, slot: str) -> None:
        """
        A slot calls this once it's restored (or deleted, to be relaunched): no runner from before runs in it any more.

        :param slot: the slot.
        """
        with self.lock:
            self.restored_slots.add(slot)
        self.wake.set()

    def watch(self, draining: threading.Event) -> None:
        """
        In a thread of its own: rounds of remove(), every RETRY_SECONDS and at once when a slot is restored, until no
        leftover is left, or draining. One left then is looked for again at the next start.

        :param draining: set once the run drains.
        """
        while not draining.is_set():
            self.wake.clear()
            if self.remove():
                return
            self.wake.wait(RETRY_SECONDS)

    def _list(self) -> Dict[int, dict]:
        """
        :return: the leftovers GitHub lists now, by ID, each logged.
        :raises GitHubError: when GitHub can't list the runners.
        """
        runners = list(self.github.runners())
        leftovers = {}
        for runner in runners:
            match = self.pattern.fullmatch(runner["name"])
            # Read after the listing: a runner a slot registered while GitHub answered is in registered by now.
            if match is None or runner["name"] in self.github.registered or runner["id"] in self.removed:
                continue
            busy = bool(runner["busy"])
            slot = f"{self.host}-{match.group(1)}"
            leftovers[runner["id"]] = {"name": runner["name"], "slot": slot, "listed_busy": busy}
            LOG.info(
                "leftover runner %s (runner %d) is %s%s",
                runner["name"],
                runner["id"],
                runner["status"],
                f" and busy: removing it once {slot} is restored" if busy else "",
            )
        return leftovers

    def _remove_one(self, runner_id: int, runner: dict) -> bool:
        """
        Removes the leftover, if it may go: once its slot is restored, or while GitHub doesn't report it busy.

        :param runner_id: its ID.
        :param runner: its name, slot and, until the first round has used it, listed_busy.
        :return: True once it's gone; False while it's busy in a slot not restored yet.
        :raises GitHubError: when GitHub fails to answer, or refuses to remove it (it can, while it reports it busy).
        """
        with self.lock:
            restored = runner["slot"] in self.restored_slots
        if not restored:
            # The listing's answer, the first round; GitHub's, after that.
            busy = runner.pop("listed_busy") if "listed_busy" in runner else self.github.busy(runner_id)
            if busy is None:
                LOG.info("leftover runner %s (runner %d) is gone", runner["name"], runner_id)
                return True
            if busy:
                return False
        LOG.info("removing leftover runner %s (runner %d)", runner["name"], runner_id)
        if not self.github.delete(runner_id):
            LOG.info("leftover runner %s (runner %d) was gone already", runner["name"], runner_id)
        return True


class Slot(threading.Thread):
    """One VM serving one job at a time, forever."""

    def __init__(
        self,
        name: str,
        config: Config,
        multipass: Multipass,
        github: GitHub,
        draining: threading.Event,
        leftovers: Optional[LeftoverRunners] = None,
    ):
        super().__init__(name=name, daemon=True)
        self.slot = name
        self.config = config
        self.multipass = multipass
        self.github = github
        self.draining = draining
        # Told every time the slot is restored; None: no leftovers to tell.
        self.leftovers = leftovers
        self.lock = threading.Lock()
        self.runner_id: Optional[int] = None
        self.process: Optional[subprocess.Popen] = None
        # Set by release_if_idle() once it has deregistered runner_id: the slot stops following that runner.
        self.released = False
        # Set by kill(), the second stop signal: the slot stops waiting on its runner.
        self.killed = threading.Event()
        # Set as run() returns, the slot stopped: a thread that ends without it ended on an error it can't retry.
        self.ended_cleanly = False

    def run(self) -> None:
        while not self.draining.is_set():
            try:
                if self.config.require_ac_power and not on_ac_power():
                    self.park()
                    continue
                self.reset()
                if self.draining.is_set():
                    break
                self.serve_one_job()
            except (MultipassError, GitHubError):
                # Anything else ends the thread, and run() then drains and exits 1, to be restarted.
                LOG.exception("[%s] failed; retrying in %d s", self.slot, RETRY_SECONDS)
                self.draining.wait(RETRY_SECONDS)
        try:
            self.multipass.stop(self.slot, discard=True)
        except MultipassError:
            LOG.exception("[%s] could not stop", self.slot)
        LOG.info("[%s] stopped", self.slot)
        self.ended_cleanly = True

    def park(self) -> None:
        """On battery: the slot stays stopped until the Mac is on AC power again."""
        LOG.info("[%s] on battery: parked", self.slot)
        self.multipass.stop(self.slot, discard=True)
        while not self.draining.is_set() and not on_ac_power():
            self.draining.wait(POWER_POLL_SECONDS)

    def reset(self) -> None:
        """Brings the slot back to how base.yaml and the pool's contents left it, and boots it."""
        if self.config.reset == "snapshot":
            with LIFECYCLE:
                LOG.info("[%s] restoring the clean snapshot", self.slot)
                self.multipass.stop(self.slot, discard=True)
                self.multipass.restore(self.slot)
                self._restored()
                if self.multipass.hyperv:
                    self.multipass.configure_hyperv(self.slot)
                LOG.info("[%s] starting", self.slot)
                self.multipass.start(self.slot)
            self.multipass.check_ready(self.slot)
        else:
            with LIFECYCLE:
                LOG.info("[%s] relaunching from %s", self.slot, self.config.cloud_init)
                self.multipass.delete(self.slot)
                self._restored()
            self.multipass.launch(self.slot, self.config)
            self.config.contents.install(self.multipass, self.slot, LAUNCH_TIMEOUT_SECONDS)

    def serve_one_job(self) -> None:
        """
        Registers a one-job runner, <runner_prefix>-<n>-<8 hex> with the slot's number for <n>, runs it in the slot
        until it exits, and deregisters it.

        :raises MultipassError: when the runner can't be started in the slot.
        :raises GitHubError: when GitHub can't register or deregister it.
        """
        number = self.slot.rpartition("-")[2]
        runner_name = f"{self.config.runner_prefix}-{number}-{uuid.uuid4().hex[:RUNNER_SUFFIX_DIGITS]}"
        runner_id, jit_config = self.github.jit_config(runner_name)
        LOG.info("[%s] registered %s (runner %d): waiting for a job", self.slot, runner_name, runner_id)
        with self.lock:
            self.runner_id, self.released = runner_id, False
        if self.draining.is_set():
            # Draining began while this runner registered: it never starts.
            with self.lock:
                self.runner_id = None
            self.github.delete(runner_id)
            return
        try:
            started = time.monotonic()
            self._follow(self.multipass.runner(self.slot, jit_config), runner_name)
            while self._runner_still_runs(runner_id):
                pause = started + RETRY_SECONDS - time.monotonic()
                if pause > 0:
                    # Not another session at once after one that ended soon after it started, or failed to start:
                    # one that drops again and again mustn't become a stream of multipass commands.
                    self.killed.wait(pause)
                    continue
                LOG.warning(
                    "[%s] the session to runner %s ended, but the runner still runs: following it again",
                    self.slot,
                    runner_name,
                )
                started = time.monotonic()
                try:
                    session = self.multipass.follow(self.slot)
                except MultipassError as error:
                    # The runner still runs: keep its registration, and try again.
                    LOG.warning(
                        "[%s] could not follow runner %s again (%s): trying again in %d s",
                        self.slot,
                        runner_name,
                        error,
                        RETRY_SECONDS,
                    )
                    continue
                self._follow(session, runner_name)
        finally:
            with self.lock:
                self.runner_id, self.process = None, None
            self.github.delete(runner_id)

    def release_if_idle(self) -> None:
        """
        Deregisters the runner if GitHub says no job has reached it yet, and ends it. A busy one finishes its job, and
        so does one GitHub doesn't know (404), to the question or to the delete: that can be a token that can't see
        it, not a runner that's gone. The slot stops following it only once GitHub has deleted it.
        """
        with self.lock:
            runner_id = self.runner_id
        if runner_id is None or self.github.busy(runner_id) is not False:
            return
        LOG.info("[%s] releasing idle runner %d", self.slot, runner_id)
        if not self.github.delete(runner_id):
            # Not a release the slot can count on: the runner may still be there, and take a job.
            LOG.warning("[%s] GitHub answered 404 to deleting runner %d: not releasing it", self.slot, runner_id)
            return
        with self.lock:
            if self.runner_id != runner_id:
                # The runner exited, and the slot moved on, while GitHub answered.
                return
            self.released = True
            process = self.process
        if process is not None and process.poll() is None:
            process.terminate()

    def kill(self) -> None:
        """Stops now: ends the runner's session (not the runner in the slot), and the slot stops waiting on it."""
        self.killed.set()
        with self.lock:
            process = self.process
        if process is not None and process.poll() is None:
            process.terminate()

    def _follow(self, process: subprocess.Popen, runner_name: str) -> None:
        """
        Logs a session's output, the runner's, until the session ends.

        :param process: the session, from Multipass.runner() or follow().
        :param runner_name: the runner's name, for the log.
        """
        with self.lock:
            self.process = process
        for line in process.stdout:
            LOG.info("[%s] %s", self.slot, line.rstrip())
        returncode = process.wait()
        LOG.info("[%s] the session to runner %s exited %d", self.slot, runner_name, returncode)

    def _restored(self) -> None:
        """
        Tells the leftovers, if any, that no runner from before runs in the slot any more. It only records that: the
        GitHub calls it leads to are watch()'s, in a thread of their own, so neither a slow GitHub nor its refusal
        holds up the slot.
        """
        if self.leftovers is not None:
            self.leftovers.restored(self.slot)

    def _runner_still_runs(self, runner_id: int) -> bool:
        """
        After a session to the runner ended: whether the runner still runs, so that the slot follows it again instead
        of restoring the slot under its job. A dropped multipass exec session ends while the runner goes on.

        The VM and the runner as they are now decide: not GitHub, which answers 404 for a runner the token can't see,
        too; nor a recovery that turned the VM off, by itself. A VM that is stopped or off runs no runner, and neither
        does one that has booted since the runner started, whatever brought it back up (see
        Multipass.runner_alive()). Asks until it gets an answer, every RETRY_SECONDS: restoring the slot on a guess
        could end a running job.

        :param runner_id: the runner's ID at GitHub, for the log.
        :return: True while the runner runs; False once it has exited, was released (release_if_idle()), or the VM is
            stopped, off, gone or has booted since the runner started, and when kill() stops the slot.
        """
        while not self.killed.is_set():
            with self.lock:
                if self.released:
                    return False
            try:
                state = self._vm_state()
                if state in (None, "Stopped", "Off"):
                    return False
                if state != "Running":
                    raise MultipassError(f"{self.slot} is {state}")
                return self.multipass.runner_alive(self.slot)
            except MultipassError as error:
                LOG.warning(
                    "[%s] can't tell whether runner %d still runs (%s): asking again in %d s",
                    self.slot,
                    runner_id,
                    error,
                    RETRY_SECONDS,
                )
                self.killed.wait(RETRY_SECONDS)
        return False

    def _vm_state(self) -> Optional[str]:
        """
        The slot's VM's state now, as multipass has it; on Windows, Off when multipass can't say and Hyper-V says the
        VM is off. A recovery can leave multipass unable to say: it says Unknown of a VM the recovery turned off, and
        its list fails every time after a recovery that couldn't start multipassd again. A VM that is off runs no
        runner. Anything else Hyper-V says, or a Hyper-V that can't say either, decides nothing.

        :return: Running, Stopped, Unknown, ...; Off, from Hyper-V only; or None when there is no such VM.
        :raises MultipassError: when multipass list fails, and Hyper-V doesn't say the VM is off (or isn't asked).
        """
        try:
            state = self.multipass.state(self.slot)
        except MultipassError as error:
            if not self.multipass.hyperv:
                raise
            try:
                hyperv_state = self.multipass.hyperv_state(self.slot)
            except MultipassError as hyperv_error:
                raise MultipassError(f"{error}; {hyperv_error}") from error
            if hyperv_state != "Off":
                raise MultipassError(f"{error}; Hyper-V says {self.slot} is {hyperv_state}") from error
            return "Off"
        if state in (None, "Stopped", "Running") or not self.multipass.hyperv:
            return state
        return "Off" if self.multipass.hyperv_state(self.slot) == "Off" else state


class Build:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """
    build: launches every slot from the cloud-init file at once, a thread each; once they have all launched, installs
    the pool's contents in each (see SlotContents), stops it, and snapshots it.

    For the slot image (see SlotImage), it builds one slot instead, under a name of its own (image_slot), whatever the
    config's slots: the same way, bounded, and stopped without a snapshot, since its disk is exported. Its contents
    count as installed only once their script has said so (see SlotContents.install).

    Bounded (Linux), each launch has a budget (see Multipass.launch), and a slot whose launch hangs (MultipassTimeout)
    is looked into (_diagnose) and deleted (_purge), and launched again once the other slots have launched: the slots
    that hung, together, which in all but the rarest build is one slot alone. No other slot launches or installs
    anything meanwhile: the contents wait until the second launches are over. A second hang fails the slot, and the
    build with it, at once (_give_up): the slots that have launched, and any whose second launch works after that, are
    deleted unbuilt instead of finished, so that no contents' time keeps build from failing. Only a hang is retried: a
    launch that fails (a cloud-init error, no ready marker, a wrong fingerprint on Docker's key) stays a failure, whose
    cause a retry would hide, and so do contents that fail or run out of their time (SlotContentsError), which are no
    hang; the other slots are built all the same. Not bounded (Mac and Windows), a hang is a failure like any other,
    every command has the time it always had, and the contents get LAUNCH_TIMEOUT_SECONDS.

    Bounded, every wait of the build has a bound:
    - before a slot's first launch, a list (BUILD_LIST_SECONDS, 30 s) and, with --force over a slot that exists, its
      delete (PURGE_SECONDS, 120 s): 150 s;
    - a launch, cloud-init and the ready check: the budget + 2 * LAUNCH_STEP_SECONDS, 510 s; 390 s the second time;
    - after a hang, the diagnosis (5 * DIAGNOSE_SECONDS) and the purge (PURGE_SECONDS + DIAGNOSE_SECONDS): 210 s;
    - once the launches are over, the contents (CONTENTS_SECONDS, 600 s), the stop and the snapshot (90 + 90 s, and no
      list: see BUILD_LIST_SECONDS): 780 s.
    The second round starts within 150 + 510 + 210 = 870 s of the start. A slot that hangs again is logged as not built
    within 870 + 390 = 1260 s; the launched slots are then deleted (PURGE_SECONDS) while it is looked into and deleted,
    and build returns 1 within 1260 + 210 = 1470 s, whatever the other slots' launches did. With no hang, build returns
    within 150 + 510 + 780 = 1440 s; when a slot's second launch works, within 1260 + 780 = 2040 s. Without --force,
    120 s sooner.
    """

    def __init__(
        self, config: Config, multipass: Multipass, force: bool, bounded: bool, image_slot: Optional[str] = None
    ) -> None:
        """
        :param config: the host's settings.
        :param multipass: the multipass CLI.
        :param force: whether a slot that exists is deleted and built again.
        :param bounded: whether each wait has the Linux bounds above, and a hang is retried.
        :param image_slot: for the slot image: the name of the one slot to build, in place of the config's slots. It
            gets no snapshot, and its contents' script must say that it ran to its end (see SlotContents.install).
            Left out, build's own case: the config's slots.
        """
        self.config = config
        self.multipass = multipass
        self.force = force
        self.bounded = bounded
        self.image_slot = image_slot
        if bounded:
            self.list_timeout, self.snapshot_timeout = BUILD_LIST_SECONDS, BUILD_SNAPSHOT_SECONDS
            self.contents_timeout = CONTENTS_SECONDS
        else:
            self.list_timeout, self.snapshot_timeout = MULTIPASS_TIMEOUT_SECONDS, SNAPSHOT_TIMEOUT_SECONDS
            self.contents_timeout = LAUNCH_TIMEOUT_SECONDS
        # The slots launched and ready, those built, and those whose launch hung once and that were deleted, in the
        # order their threads got there: a thread that ended on an unexpected error never gets to any of them.
        self.launched: List[str] = []
        self.built: List[str] = []
        self.hung: List[str] = []
        # The slot that hung twice, once one has: the build has failed, and no slot is finished any more (_give_up).
        self.hung_twice: Optional[str] = None
        # Held while launched or hung_twice change.
        self.lock = threading.Lock()

    def run(self) -> int:
        """
        Launches the slots, then those whose launch hung again; then, unless a slot hung twice, installs the pool's
        contents in every slot that has launched, and stops and snapshots it.

        :return: 0 when every slot is built (or already exists, without force), 1 otherwise.
        """
        names = [self.image_slot] if self.image_slot else self.config.slot_names()
        if self.config.contents.empty:
            LOG.info("the slots get base.yaml's setup alone: the config names no packages, apt repositories or images")
        else:
            LOG.info("the slots get base.yaml's setup and the pool's contents: %s", self.config.contents.summary())
        self._round(self._launch_one, names, False)
        if self.hung:
            hung = [name for name in names if name in self.hung]
            LOG.info("launching %s again, alone, now that the other slots have launched", ", ".join(hung))
            self._round(self._launch_one, hung, True)
        if self.hung_twice is None:
            self._round(self._finish_one, [name for name in names if name in self.launched])
        failures = [name for name in names if name not in self.built]
        if failures:
            LOG.error("failed: %s", ", ".join(failures))
            return 1
        return 0

    def _diagnose(self, name: str) -> None:
        """
        Logs what multipass and the host know about a slot whose launch hung, as SEC-91's test scripts did: multipass
        list and info, the slot's qemu process, what multipassd's journal says about it, and cloud-init's status in it
        if the slot answers. Each command gets DIAGNOSE_SECONDS; one that fails or doesn't answer is logged as such,
        and the rest still run.

        :param name: the slot.
        """
        path = self.multipass.path
        self._report(name, "multipass list", [path, "list"])
        self._report(name, f"multipass info {name}", [path, "info", name])
        qemu = re.compile(f"qemu-system.*/instances/{re.escape(name)}/")
        self._report(
            name,
            "its qemu process: PID, time since it started, CPU time, command",
            ["/usr/bin/ps", "-eo", "pid=,etime=,time=,args="],
            qemu.search,
        )
        # The slot's name, not followed by a digit: mac-1 isn't mac-10.
        mentions = re.compile(re.escape(name) + r"(?!\d)")
        self._report(
            name,
            "multipassd's journal about it, the last hour",
            ["/usr/bin/journalctl", "--unit", MULTIPASSD_UNIT, "--output", "cat", "--no-pager", "--since=-1h"],
            mentions.search,
        )
        self._report(name, "cloud-init in it", [path, "exec", name, "--", "cloud-init", "status", "--long"])

    def _discard(self, name: str) -> None:
        """
        Deletes a slot that has launched, once another has hung twice: the build has failed, and the slot isn't
        finished. Deleted, the next build doesn't take it for built.

        :param name: the slot.
        """
        LOG.warning(
            "[%s] not built: %s hung twice, and the build fails at once: deleting it, so that the next build builds it",
            name,
            self.hung_twice,
        )
        try:
            self.multipass.run("delete", "--purge", name, timeout=PURGE_SECONDS)
        except MultipassError:
            LOG.exception(
                "[%s] could not be deleted: delete it (multipass delete --purge %s) before the next build", name, name
            )

    def _finish_one(self, name: str) -> None:
        """
        Finishes one slot that has launched, in a thread of its own: installs the pool's contents in it, stops it, and
        snapshots it. A failure is logged; contents that fail say what failed.

        :param name: the slot.
        """
        try:
            self.config.contents.install(self.multipass, name, self.contents_timeout, proof=self.image_slot is not None)
            self._snapshot(name)
            LOG.info("[%s] built", name)
            self.built.append(name)
        except SlotContentsError as error:
            LOG.error("[%s] build failed: %s", name, error)
        except MultipassError:
            LOG.exception("[%s] build failed", name)

    def _give_up(self, name: str) -> List[threading.Thread]:
        """
        After a slot's second hang: the build has failed. Deletes every slot that has launched, each in a thread of its
        own, while the slot that hung is looked into: none will be finished.

        :param name: the slot that hung twice.
        :return: the threads that delete them, started, for the slot's thread to wait for; none when another slot
            hung twice before.
        """
        with self.lock:
            if self.hung_twice is not None:
                return []
            self.hung_twice = name
            deletions = [threading.Thread(target=self._discard, args=(other,)) for other in self.launched]
        for thread in deletions:
            thread.start()
        return deletions

    def _hung(self, name: str, again: bool, error: MultipassTimeout) -> None:
        """
        After the slot's launch hung: logs it, looks into it, and deletes it: to be launched again the first time (run()
        does), and so that the next build doesn't take it for built the second, when the build fails at once
        (_give_up).

        :param name: the slot.
        :param again: whether its launch hung once already.
        :param error: what hung.
        :raises MultipassError: when the slot can't be deleted (see _purge): then it isn't launched again.
        """
        deletions: List[threading.Thread] = []
        if again:
            LOG.error("[%s] the launch hung again (%s): not built", name, error)
            deletions = self._give_up(name)
        else:
            LOG.error("[%s] the launch hung (%s): deleting the slot, to launch it again", name, error)
        try:
            self._diagnose(name)
            self._purge(name)
        finally:
            # The launched slots' deletions run meanwhile: done by the time this slot's thread is.
            for thread in deletions:
                thread.join()
        if not again:
            self.hung.append(name)

    def _round(self, step: Callable[..., None], names: List[str], *args: object) -> None:
        """
        Runs a step of the build for the slots at once, a thread each, and returns once every one has done it or failed.

        :param step: _launch_one or _finish_one.
        :param names: the slots.
        :param args: the step's arguments after the slot's name.
        """
        threads = [threading.Thread(target=step, args=(name, *args)) for name in names]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _snapshot(self, name: str) -> None:
        """
        Stops a slot that has launched and has its contents, and takes its clean snapshot (with reset: "snapshot"; never
        of the slot image's slot).

        :param name: the slot.
        :raises MultipassError: when the slot doesn't stop, or the snapshot fails.
        """
        if self.bounded:
            # After a launch and a ready check that succeeded, the slot is Running; if it isn't, multipass stop says so
            # itself. No list first (see BUILD_LIST_SECONDS).
            self.multipass.run("stop", name, timeout=BUILD_STOP_SECONDS)
        else:
            self.multipass.stop(name)
        if self.config.reset == "snapshot" and not self.image_slot:
            self.multipass.snapshot(name, timeout=self.snapshot_timeout)

    def _launch_one(self, name: str, again: bool) -> None:
        """
        Launches one slot, in a thread of its own, deleting it first if it exists and --force says so. A hang, bounded,
        has run() launch it again; a second hang fails the build at once (_give_up). A failure is logged.

        :param name: the slot.
        :param again: True when its launch hung once already, and the slot was deleted: a second hang fails it.
        """
        try:
            if not again and self.multipass.state(name, self.list_timeout) is not None:
                if not self.force:
                    LOG.info("[%s] exists; --force rebuilds it", name)
                    self.built.append(name)
                    return
                if self.image_slot:
                    LOG.info("[%s] an earlier run left it: deleting it first", name)
                if self.bounded:
                    # The list above found it: no second one, as Multipass.delete would make.
                    self.multipass.run("delete", "--purge", name, timeout=PURGE_SECONDS)
                else:
                    self.multipass.delete(name)
            LOG.info("[%s] launching from %s", name, self.config.cloud_init)
            budget = (RETRY_BUDGET_SECONDS if again else LAUNCH_BUDGET_SECONDS) if self.bounded else None
            try:
                self.multipass.launch(name, self.config, budget)
            except MultipassTimeout as error:
                if not self.bounded:
                    raise
                self._hung(name, again, error)
                return
            with self.lock:
                if self.hung_twice is None:
                    self.launched.append(name)
                    return
            # Another slot hung twice while this one launched again.
            self._discard(name)
        except MultipassError:
            LOG.exception("[%s] build failed", name)

    def _purge(self, name: str) -> None:
        """
        Deletes and purges a slot whose launch hung: so that it can be launched again, or, after a second hang, so that
        the next build doesn't take it for built. delete --purge gets PURGE_SECONDS. When it fails, one multipass list
        (DIAGNOSE_SECONDS) says whether the slot is gone: a launch can hang before multipassd has created the instance,
        and delete fails for one that doesn't exist.

        :param name: the slot.
        :raises MultipassError: when the slot may be left, whole or half-deleted. The log says so, and what to do.
        """
        todo = (
            f"delete it (multipass delete --purge {name}) before the next build, which takes a slot that exists for "
            "built"
        )
        try:
            self.multipass.run("delete", "--purge", name, timeout=PURGE_SECONDS)
            LOG.info("[%s] deleted", name)
            return
        except MultipassTimeout:
            LOG.error(
                "[%s] multipass delete --purge took over %d s: it may be left half-deleted; %s",
                name,
                PURGE_SECONDS,
                todo,
            )
            raise
        except MultipassError as error:
            failed = error
        try:
            state = self.multipass.states(timeout=DIAGNOSE_SECONDS).get(name)
        except MultipassError:
            LOG.error(
                "[%s] %s, and multipass list can't say whether it's gone: it may be left half-deleted; %s",
                name,
                failed,
                todo,
            )
            raise
        if state is not None:
            LOG.error("[%s] %s, and it's still there (%s); %s", name, failed, state, todo)
            raise failed
        LOG.info("[%s] there was no instance to delete", name)

    @staticmethod
    def _report(name: str, title: str, argv: List[str], keep: Optional[Callable[[str], object]] = None) -> None:
        """
        Runs one of _diagnose()'s commands, and logs the last DIAGNOSE_LINES lines of its output.

        :param name: the slot, for the log.
        :param title: what the command shows.
        :param argv: the command, by its full path.
        :param keep: the lines to log, by a test of each; all of them if left out.
        """
        LOG.debug("%s", " ".join(argv))
        try:
            result = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=DIAGNOSE_SECONDS, check=False
            )
        except subprocess.TimeoutExpired:
            LOG.warning("[%s] %s: no answer in %d s", name, title, DIAGNOSE_SECONDS)
            return
        except OSError as error:
            LOG.warning("[%s] %s: could not run %s: %s", name, title, argv[0], error)
            return
        lines = [
            line.rstrip()
            for output in (result.stdout, result.stderr)
            for line in output.decode("utf-8", errors="replace").splitlines()
            if line.strip() and (keep is None or keep(line))
        ][-DIAGNOSE_LINES:]
        LOG.warning("[%s] %s (exit %d):%s", name, title, result.returncode, "" if lines else " nothing")
        for line in lines:
            LOG.warning("[%s]     %s", name, line[:DIAGNOSE_LINE_LENGTH])


def build(config: Config, multipass: Multipass, force: bool) -> int:
    """
    Creates the slots from base.yaml, in parallel, installs the pool's contents in each, and snapshots each one stopped
    (see Build). On Linux, every wait is bounded, and a slot whose launch hangs is launched again.

    :return: 0 when every slot is built (or already exists, without force), 1 otherwise.
    """
    return Build(config, multipass, force, sys.platform.startswith("linux")).run()


class SlotImageLock:
    """
    One slot-image at a time on a host. Every run builds the same instance, SLOT_IMAGE_NAME, and deletes one that it
    finds there: two runs at once would take each other's slot for a leftover, and one could export the other's disk
    before it is cleaned. So a run holds this lock from before it looks for a leftover until its image has its name
    and its staging file is gone, whatever the two runs' outputs.

    The lock is flock(2)'s, on a file that only root creates, taken without waiting: a run that finds it taken fails
    at once, and has touched nothing. The kernel drops it when its holder ends, however that ends, so no lock is ever
    stale, and none needs breaking.
    """

    def __init__(self, path: str) -> None:
        """
        :param path: the lock's file: SLOT_IMAGE_LOCK.
        """
        self.path = path
        self._descriptor: Optional[int] = None

    def __enter__(self) -> "SlotImageLock":
        """
        Takes the lock, or fails at once.

        :return: the lock, held.
        :raises SlotImageError: when another run holds it, or its file can't be opened.
        """
        # Linux's, as slot-image is: Windows has no fcntl, and runnerd runs there too.
        import fcntl  # pylint: disable=import-outside-toplevel

        try:
            descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise SlotImageError(f"could not open the lock of slot-image, {self.path}: {error}") from error
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(descriptor)
            if isinstance(error, BlockingIOError):
                raise SlotImageError(
                    f"another slot-image is making an image on this host (it holds {self.path}): one runs at a time, "
                    f"since each builds {SLOT_IMAGE_NAME}. Nothing was touched"
                ) from error
            raise SlotImageError(f"could not take the lock of slot-image, {self.path}: {error}") from error
        self._descriptor = descriptor
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        """
        Gives the lock up: closing its file does.

        :param exc_type: the class of the exception that ended the run, if one did.
        :param exc_value: the exception.
        :param exc_traceback: its traceback.
        """
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None


class StagedImage:
    """
    The file a slot image is exported to before it has the output's name: a new file beside the output, which this run
    creates itself, exclusively, under a name that no run had before (<output>.<8 hex digits>.partial). Nothing that an
    earlier run left, or that a link stands in for, is ever written to, published or removed:

    - created with O_EXCL, it is no file that was there, and no link to the output or to anything else;
    - the converter writes to the file this run has open, by its descriptor (target), not to the path: should the
      path name another file by then, a link to the earlier image say, nothing is written through it;
    - sync() and publish() go on only while the path still names the file this run created, and the image has the
      output's name only after its bytes are on the disk;
    - leaving the with block removes the file unless it was published, and only if it is still this run's.

    A run that is killed leaves its file there: nothing reads it, and it can be removed.
    """

    def __init__(self, output: str) -> None:
        """
        :param output: the image's file, by its full path.
        """
        self.output = output
        self.path = f"{output}.{uuid.uuid4().hex[:8]}{SLOT_IMAGE_PARTIAL}"
        self._descriptor: Optional[int] = None
        self._published = False

    def __enter__(self) -> "StagedImage":
        """
        Creates the file, empty, with the mode a new file gets from the process's umask.

        :return: the staged image, its file there.
        :raises SlotImageError: when the file can't be created: its directory can't be written, say.
        """
        try:
            self._descriptor = os.open(
                self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644
            )
        except OSError as error:
            raise SlotImageError(f"could not create {self.path}, the file the image is exported to: {error}") from error
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        """
        Removes the file, unless it was published or is no longer the one this run created, and closes it.

        :param exc_type: the class of the exception that ended the run, if one did.
        :param exc_value: the exception.
        :param exc_traceback: its traceback.
        """
        if self._descriptor is None:
            return
        try:
            if not self._published and self._ours():
                os.remove(self.path)
        except OSError as error:
            LOG.warning("could not remove %s: %s", self.path, error)
        finally:
            os.close(self._descriptor)
            self._descriptor = None

    # --- Public properties ---

    @property
    def descriptor(self) -> int:
        """
        :return: the file, as this run has it open: for the converter's process to inherit.
        :raises SlotImageError: outside the with block: there is no file then.
        """
        if self._descriptor is None:
            raise SlotImageError(f"{self.path} isn't open: the image is exported inside the with block")
        return self._descriptor

    @property
    def target(self) -> str:
        """
        :return: what the converter is told to write: the open file itself, as a process that has inherited its
            descriptor names it on Linux, /proc/self/fd/<descriptor>. Whatever the path names by then, that is the
            file this run created.
        """
        return f"/proc/self/fd/{self.descriptor}"

    # --- Public methods ---

    def publish(self) -> None:
        """
        Gives the file the output's name, in one step: the name never holds part of an image. Call it after sync().

        :raises SlotImageError: when the path no longer names this run's file, or the file can't be renamed.
        """
        try:
            if not self._ours():
                raise SlotImageError(f"{self.path} isn't the file this run exported to any more: it isn't published")
            os.replace(self.path, self.output)
        except OSError as error:
            raise SlotImageError(f"the image couldn't be given its name, {self.output}: {error}") from error
        self._published = True

    def sync(self) -> int:
        """
        Has the exported bytes on the disk, so that the output's name is never ahead of them.

        :return: the file's size, in bytes.
        :raises SlotImageError: when the path no longer names this run's file, the file is empty, or the sync fails.
        """
        try:
            if not self._ours():
                raise SlotImageError(f"{self.path} isn't the file this run created any more: it isn't published")
            os.fsync(self._descriptor)
            size = os.fstat(self._descriptor).st_size
        except OSError as error:
            raise SlotImageError(f"the export, {self.path}, couldn't be synced to the disk: {error}") from error
        if size == 0:
            raise SlotImageError(f"qemu-img exited 0 and wrote nothing to {self.path}")
        return size

    # --- Private methods ---

    def _ours(self) -> bool:
        """
        :return: whether the path still names the file this run created, and not a link or a file put in its place.
        """
        try:
            there = os.lstat(self.path)
        except FileNotFoundError:
            return False
        created = os.fstat(self._descriptor)
        return (there.st_dev, there.st_ino) == (created.st_dev, created.st_ino)


class SlotImage:
    """
    The slot image: one slot's disk, as a file that hosts make their slots from, in place of building each slot from
    base.yaml and downloading the same packages on every host. A config makes slots from it with image, the file as a
    file:// URL, and cloud_init, slot.yaml: build needs nothing more for it.

    make() makes the image, on Linux, as root, one run at a time on a host (SlotImageLock):

    1. It builds one slot, SLOT_IMAGE_NAME, whatever the config's slots: as build builds a pool's on Linux (see Build),
       from the config's image, cloud_init, cpus, memory, disk and contents, every wait bounded, a hung launch looked
       into and launched once more, the slot stopped. A slot of that name that an earlier run left is deleted first.
       No snapshot is taken. The contents' script must say that it ran to its end (CONTENTS_INSTALLED): its exit code
       alone doesn't.
    2. It boots the slot once more, which also shows that the slot boots, and runs SLOT_CLEAN_SCRIPT in it, as root. The
       script reaches the slot as the other scripts do, on multipass transfer's standard input, which is a pipe. Only
       its last line, SLOT_CLEANED, says that it ran to its end: its exit code doesn't.
    3. It stops the slot, and forces it off if it doesn't stop: the clean-up has synced its disk. Nothing boots the
       slot again after that.
    4. It exports the slot's one disk with qemu-img (SLOT_IMAGE_CONVERT) to a new file beside the output (StagedImage).
    5. It deletes the slot, and only then gives the file the output's name.

    A step that fails ends it: no file has the output's name unless an earlier run left one, which is untouched; the
    file beside it is removed; and the slot is left as it is, to be looked into, until the next run deletes it. Two
    failures leave no slot: a launch that hung twice, after which Build has looked into the slot and deleted it, and
    a rename that fails in step 5, when the slot is deleted already. So the output is there only when the image is
    whole and nothing is left of its making. The token is never read.

    Every wait has a bound. The build's are Build's: 1350 s with no hang, 1950 s when the launch hangs once and works
    the second time. After it: the boot (SLOT_IMAGE_START_SECONDS, 300 s), the script's transfer
    (CONTENTS_TRANSFER_SECONDS, 30 s), the clean-up (SLOT_IMAGE_CLEAN_SECONDS, 300 s), the stop and the forced one
    (SLOT_IMAGE_STOP_SECONDS, 120 s each), the export (SLOT_IMAGE_EXPORT_SECONDS, 600 s) and the delete
    (PURGE_SECONDS, 120 s): 1590 s. In all, 3540 s at most, under an hour. On EC2 the same steps, run as a script,
    took about 4 minutes (m7i-flex.xlarge, ec2.json's 16 packages, 2026-12-24): 187 s for the slot, 17 s for the boot,
    the clean-up and the stop, 29 s for the export.

    image_id() names the image by what goes into it. Hosts that share an image name it so: a host that finds none
    under its ID makes one.
    """

    def __init__(self, config: Config, multipass: Multipass) -> None:
        """
        :param config: the settings the image is made from: image, cloud_init, cpus, memory, disk and the contents.
        :param multipass: the multipass CLI, which make() runs; image_id() doesn't.
        """
        self.config = config
        self.multipass = multipass
        self.name = SLOT_IMAGE_NAME
        # Whether the slot is there for a failure to leave: from its build until its deletion, unless its launch hung
        # twice, when Build deleted it.
        self.slot_left = False

    # --- Public methods ---

    @staticmethod
    def check_apart(image: str, what: str, path: Optional[str]) -> None:
        """
        The image needs a file of its own: no name of the log, which runnerd appends to before the image is made and
        after; of the lock's file, which a run creates; or of the config and its cloud-init file, which the image
        would replace. For the log and the lock, checked before their file is opened.

        :param image: the image's file, by its full path (see resolve()).
        :param what: what the other file is, for the error: --log, say.
        :param path: the other file, as it will be opened, or None when there is none.
        :raises SlotImageError: when both are one path once the file system has resolved them, there or not, or one
            file under two names (a link).
        """
        if path is None:
            return
        same = os.path.realpath(path) in (image, os.path.realpath(image))
        if not same and os.path.exists(path) and os.path.exists(image):
            same = os.path.samefile(path, image)
        if same:
            raise SlotImageError(
                f"{what}, {path}, and --output, {image}, are the same file: the image needs a file of its own"
            )

    @staticmethod
    def check_host() -> None:
        """
        The image is made on Linux, as root: the bounds of the slot's build and the second launch after a hang are
        build's on Linux, and the slot's disk is read from Multipass's own directory.

        :raises SlotImageError: anywhere else, and for any other user.
        """
        if not sys.platform.startswith("linux"):
            raise SlotImageError(f"slot-image runs on Linux only, as root: this is {sys.platform}")
        if os.geteuid() != 0:
            raise SlotImageError("slot-image runs on Linux only, as root: run it as root")

    @classmethod
    def files(cls, output: str, log: Optional[str], config: str) -> Tuple[str, Optional[str]]:
        """
        What slot-image's command line is held to before any file is opened, its log's among them: the host is Linux,
        and the user root, so that nothing is written elsewhere; and the image has a file of its own, which is no name
        of the log or of the config. The output and the log are resolved here, once: the paths that are compared are
        the ones that are then opened.

        :param output: the image's file, as --output names it.
        :param log: the log's file, as --log names it, or None.
        :param config: the config's file, as --config names it.
        :return: the output and the log, by their full paths (see resolve()); the log None when there is none.
        :raises SlotImageError: when the host or the user is another, a path names no file or has no directory, or
            the output is the log's file or the config's.
        """
        cls.check_host()
        output = cls.resolve(output)
        if log is not None:
            log = cls.resolve(log, "the log")
        cls.check_apart(output, "--log", log)
        cls.check_apart(output, "--config", config)
        return output, log

    def image_id(self) -> str:
        """
        The image's ID: a SHA-256, in hex, of everything that decides what the image holds. Two configs with one ID
        ask for the same image:

        - the cloud-init file's bytes (base.yaml's, with its runner's version), whatever the file's path;
        - the config's image and disk, as Config reads them, their defaults included;
        - the contents, as they reach the slot (SlotContents.document()), and the script that installs them;
        - the clean-up's script, how the disk is exported (SLOT_IMAGE_CONVERT), and SLOT_IMAGE_RECIPE;
        - the machine's architecture: an image boots only on the one it was made on.

        Nothing else of the config counts: host, runner_prefix, slots, cpus, memory, labels, org and the token's
        settings change no byte of the image, and neither does the order of the config's keys or its white space. The
        ID covers what is asked for, not what that resolved to: not the packages' versions, nor the build of Ubuntu
        that the name noble stood for that day.

        It reads the config and the cloud-init file, and nothing else: it needs no Multipass, no root and no network.

        :return: the ID: 64 hex digits.
        :raises SlotImageError: when the cloud-init file can't be read.
        """
        try:
            with open(self.config.cloud_init, "rb") as cloud_init_file:
                cloud_init = cloud_init_file.read()
        except OSError as error:
            raise SlotImageError(f"could not read the cloud-init file: {error}") from error
        inputs = {
            "architecture": platform.machine(),
            "clean_script_sha256": hashlib.sha256(SLOT_CLEAN_SCRIPT.encode()).hexdigest(),
            "cloud_init_sha256": hashlib.sha256(cloud_init).hexdigest(),
            "contents": json.loads(self.config.contents.document()),
            "contents_script_sha256": hashlib.sha256(SLOT_CONTENTS_SCRIPT.encode()).hexdigest(),
            "disk": self.config.disk,
            "export": SLOT_IMAGE_CONVERT,
            "image": self.config.image,
            "recipe": SLOT_IMAGE_RECIPE,
        }
        # One spelling for one set of inputs: the keys sorted, no white space, ASCII alone.
        document = json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        LOG.debug("the slot image's ID is the SHA-256 of %s", document)
        return hashlib.sha256(document.encode()).hexdigest()

    def make(self, output: str) -> None:
        """
        Makes the image, and gives it the output's name once it is whole and its slot is deleted (see the class).
        Before the slot's build, it checks what would fail the run only after it: the host, the output's name and
        directory, qemu-img and the cloud-init file; and that the output is no name of the cloud-init file or of the
        lock's. Then it takes the host's lock, and creates the file it exports to.

        :param output: the image's file. Multipass reads an image only where its snap may: under
            /var/snap/multipass/common, say.
        :raises SlotImageError: when this isn't Linux, or root; when the output names no file, or is the cloud-init
            file or the lock's; when qemu-img, the output's directory or the cloud-init file is missing; when another
            run holds the lock; when the slot isn't built; or when the clean-up, the export or the image's naming
            fails.
        :raises MultipassError: when a multipass command of the later steps fails or runs out of its time.
        """
        self.check_host()
        started = time.monotonic()
        output = self.resolve(output)
        self.check_apart(output, "the config's cloud_init", self.config.cloud_init)
        self.check_apart(output, "slot-image's lock", SLOT_IMAGE_LOCK)
        self._check_export(output)
        image_id = self.image_id()
        with SlotImageLock(SLOT_IMAGE_LOCK), StagedImage(output) as staged:
            LOG.info("making the slot image %s, from %s and the config's contents", image_id, self.config.cloud_init)
            deleted = False
            try:
                self._build()
                self._clean()
                self._stop()
                size = self._export(staged)
                self._delete()
                deleted = True
                staged.publish()
            except (SlotImageError, MultipassError):
                if self.slot_left:
                    LOG.error(
                        "[%s] left as it is, to be looked into: multipass list says whether it is there, and how; "
                        "multipass exec %s -- <command> boots it and runs a command in it. The next slot-image deletes "
                        "it first",
                        self.name,
                        self.name,
                    )
                elif deleted:
                    LOG.error(
                        "[%s] was deleted before the image could be given its name: nothing of this run is left to "
                        "look into, and its export is removed",
                        self.name,
                    )
                raise
        LOG.info(
            "the slot image is %s: %d bytes (%.2f GB), made in %d s", output, size, size / 1e9, self._since(started)
        )

    @staticmethod
    def resolve(path: str, what: str = "the output") -> str:
        """
        The full path of a file that slot-image writes, the image or its log, as the file system reads it: its
        directory with every link in it followed, in the order the path names them, and its last part as it is given.
        A path isn't tidied as text: where d/link is a link, d/link/../out is in the directory above the link's
        target, not in d; and where d/missing isn't there, d/missing/../out is no file at all, not d/out. A path is
        resolved once, and what is compared, opened and renamed is the result.

        :param path: the file, as it was named.
        :param what: what the file is, for the error.
        :return: its directory's real path, and its name.
        :raises SlotImageError: when the path's last part names no file (it ends in a slash, or is . or ..), or its
            directory isn't one that is there: a part of it is missing, or is a file.
        """
        directory, name = os.path.split(path)
        if name in ("", os.curdir, os.pardir):
            raise SlotImageError(f"{what}, {path}, names no file: its last part is a directory's")
        # Before the links are followed: realpath() passes over a part that isn't there, and what follows it.
        if not os.path.isdir(directory or os.curdir):
            raise SlotImageError(f"{what}'s directory, {directory}, isn't there")
        return os.path.join(os.path.realpath(directory or os.curdir), name)

    # --- Private methods ---

    def _build(self) -> None:
        """
        Builds the image's slot, stopped, as build builds a pool's on Linux, and deletes one an earlier run left first.

        :raises SlotImageError: when it isn't built: the log has the cause, as build logs it.
        """
        started = time.monotonic()
        LOG.info(
            "[%s] building the image's slot, from %s: %d CPUs, %s of memory, a disk of %s",
            self.name,
            self.config.image,
            self.config.cpus,
            self.config.memory,
            self.config.disk,
        )
        slot_build = Build(self.config, self.multipass, force=True, bounded=True, image_slot=self.name)
        code = slot_build.run()
        self.slot_left = slot_build.hung_twice is None
        if code != 0:
            raise SlotImageError(f"{self.name}, the image's slot, wasn't built: the cause is above")
        LOG.info("[%s] built and stopped, in %d s", self.name, self._since(started))

    @staticmethod
    def _check_export(output: str) -> None:
        """
        What the export needs, checked before the slot is built: qemu-img, and an output whose name is free, or a
        file's, or a link's: the image takes the name's place.

        :param output: the image's file, by its full path (see resolve()).
        :raises SlotImageError: when qemu-img isn't installed, or the output is a directory, or something else that
            is no file: a device, a pipe or a socket.
        """
        if not (os.path.isfile(QEMU_IMG) and os.access(QEMU_IMG, os.X_OK)):
            raise SlotImageError(
                f"there is no {QEMU_IMG}, which exports the slot's disk: install the package qemu-utils "
                "(apt-get install qemu-utils)"
            )
        if os.path.isdir(output):
            raise SlotImageError(f"the output, {output}, is a directory: name the image's file")
        try:
            mode = os.lstat(output).st_mode
        except FileNotFoundError:
            return
        except OSError as error:
            raise SlotImageError(f"could not look at the output, {output}: {error}") from error
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise SlotImageError(
                f"the output, {output}, is there and is no file: the image would take the place of a device, a pipe or "
                "a socket"
            )

    def _clean(self) -> None:
        """
        Boots the slot once more, sends it SLOT_CLEAN_SCRIPT, and runs the script in it, as root.

        :raises SlotImageError: when the script fails, or exits 0 without SLOT_CLEANED as the last line it printed,
            whole (see LastLine): it never ran, or stopped half-way.
        :raises MultipassError: when the slot doesn't boot, the script can't be sent, or a step runs out of its time.
        """
        started = time.monotonic()
        LOG.info("[%s] booting it once more, to clean it", self.name)
        self.multipass.run("start", self.name, timeout=SLOT_IMAGE_START_SECONDS)
        self.multipass.run(
            "transfer",
            "-",
            f"{self.name}:{SLOT_CLEAN_SCRIPT_PATH}",
            timeout=CONTENTS_TRANSFER_SECONDS,
            stdin=SLOT_CLEAN_SCRIPT.encode(),
        )
        result = self.multipass.run(
            "exec",
            self.name,
            "--",
            "sudo",
            "bash",
            SLOT_CLEAN_SCRIPT_PATH,
            check=False,
            timeout=SLOT_IMAGE_CLEAN_SECONDS,
        )
        if result.returncode != 0:
            said = self._lines(result.stderr)
            cause = said[-1] if said else "it said nothing on its standard error"
            raise SlotImageError(f"the clean-up failed in {self.name} (exit {result.returncode}): {cause}")
        last = LastLine.printed(result.stdout)
        if last != SLOT_CLEANED:
            # As Python writes a string, so that a character that only looks like a line's end shows.
            if not result.stdout.strip():
                saw = "it printed nothing"
            elif last is None:
                saw = f"what it printed doesn't end in a line feed: {result.stdout[-SLOT_IMAGE_SAID_CHARACTERS:]!r}"
            else:
                saw = f"its last line is {last[-SLOT_IMAGE_SAID_CHARACTERS:]!r}"
            raise SlotImageError(
                f"the clean-up exited 0 in {self.name} without its last line, {SLOT_CLEANED!r}: {saw}. Its script "
                "never ran, or didn't run to its end: nothing is exported"
            )
        LOG.info("[%s] booted once more and cleaned, in %d s", self.name, self._since(started))

    def _delete(self) -> None:
        """
        Deletes the slot, once its disk is exported.

        :raises MultipassError: when it can't be deleted: the image doesn't get its name then.
        """
        started = time.monotonic()
        self.multipass.run("delete", "--purge", self.name, timeout=PURGE_SECONDS)
        self.slot_left = False
        LOG.info("[%s] deleted, in %d s", self.name, self._since(started))

    def _disk(self) -> str:
        """
        :return: the slot's disk: the one file in the slot's directory that ends as a disk does (SLOT_IMAGE_DISKS).
        :raises SlotImageError: when the directory can't be listed, or holds no such file, or more than one: the error
            names what it holds.
        """
        directory = os.path.join(MULTIPASS_INSTANCES, self.name)
        try:
            found = sorted(os.listdir(directory))
        except OSError as error:
            raise SlotImageError(f"could not look for {self.name}'s disk: {error}") from error
        disks = [
            name for name in found if name.endswith(SLOT_IMAGE_DISKS) and os.path.isfile(os.path.join(directory, name))
        ]
        if len(disks) != 1:
            ends = " or ".join(SLOT_IMAGE_DISKS)
            raise SlotImageError(
                f"{self.name} has {len(disks) or 'no'} disk{'' if len(disks) == 1 else 's'} in {directory}, where a "
                f"slot has one file that ends in {ends}: found {', '.join(found) or 'nothing'}"
            )
        return os.path.join(directory, disks[0])

    def _export(self, staged: StagedImage) -> int:
        """
        Exports the stopped slot's disk with qemu-img, by its full path, into the file this run created for it, and has
        the file's bytes on the disk before it returns. qemu-img inherits the open file, and is told to write that
        (StagedImage.target), not the file's path.

        :param staged: the file to write, beside the output.
        :return: the exported image's size, in bytes.
        :raises SlotImageError: when the disk isn't found, or qemu-img fails, runs out of its time, or writes nothing;
            or when the file can't be synced, or is no longer the one this run created.
        """
        started = time.monotonic()
        disk = self._disk()
        argv = [QEMU_IMG, *SLOT_IMAGE_CONVERT, disk, staged.target]
        LOG.info("[%s] exporting its disk, %s, to %s", self.name, disk, staged.path)
        LOG.debug("%s", " ".join(argv))
        try:
            result = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=SLOT_IMAGE_EXPORT_SECONDS,
                check=False,
                pass_fds=(staged.descriptor,),
            )
        except subprocess.TimeoutExpired as error:
            raise SlotImageError(f"the export of {disk} took over {SLOT_IMAGE_EXPORT_SECONDS} s") from error
        except OSError as error:
            raise SlotImageError(f"could not run {QEMU_IMG}: {error}") from error
        if result.returncode != 0:
            said = self._lines(result.stderr.decode("utf-8", errors="replace"))
            cause = said[-1] if said else "it said nothing on its standard error"
            raise SlotImageError(f"the export of {disk} failed: qemu-img exited {result.returncode}: {cause}")
        size = staged.sync()
        try:
            used = os.path.getsize(disk)
        except OSError as error:
            raise SlotImageError(f"could not read the size of {disk}: {error}") from error
        LOG.info(
            "[%s] exported in %d s: a disk of %d bytes to a file of %d bytes",
            self.name,
            self._since(started),
            used,
            size,
        )
        return size

    @staticmethod
    def _lines(said: str) -> List[str]:
        """
        What a program said, for an error to quote. Not for telling whether a script ran to its end: LastLine does.

        :param said: what a program printed.
        :return: its lines that hold anything, stripped, and cut to SLOT_IMAGE_SAID_CHARACTERS.
        """
        return [line.strip()[:SLOT_IMAGE_SAID_CHARACTERS] for line in said.splitlines() if line.strip()]

    @staticmethod
    def _since(started: float) -> int:
        """
        :param started: a time, by time.monotonic().
        :return: the whole seconds since.
        """
        return int(time.monotonic() - started)

    def _stop(self) -> None:
        """
        Stops the cleaned slot. One that doesn't stop gracefully in SLOT_IMAGE_STOP_SECONDS is forced off, which is
        safe once the clean-up has synced its disk: what the slot writes after that isn't the image's.

        :raises MultipassError: when the slot can't be forced off either.
        """
        started = time.monotonic()
        try:
            self.multipass.run("stop", self.name, timeout=SLOT_IMAGE_STOP_SECONDS)
        except MultipassError as error:
            LOG.warning(
                "[%s] didn't stop gracefully (%s): forcing it off, which is safe now that the clean-up has synced its "
                "disk",
                self.name,
                error,
            )
            self.multipass.run("stop", "--force", self.name, timeout=SLOT_IMAGE_STOP_SECONDS)
        LOG.info("[%s] stopped, in %d s", self.name, self._since(started))


def slot_image(config_file: str, output: str) -> int:
    """
    Makes the slot image a config asks for (see SlotImage.make): on Linux, as root. Elsewhere it says so, before it
    reads the config or runs anything.

    :param config_file: the config's path.
    :param output: the image's file.
    :return: 0 once the image has the output's name; 1 otherwise, with the cause in the log.
    """
    try:
        SlotImage.check_host()
        config = Config(config_file)
        SlotImage(config, Multipass(config.multipass)).make(output)
    except (SlotImageError, MultipassError) as error:
        LOG.error("no slot image: %s", error)
        return 1
    return 0


def slot_image_id(config: Config) -> int:
    """
    Prints the ID of the slot image the config asks for (see SlotImage.image_id): one line, and nothing else on
    standard output.

    :param config: the host's settings.
    :return: 0 once the ID is printed; 1 when it can't be told, with the cause in the log.
    """
    try:
        image_id = SlotImage(config, Multipass(config.multipass)).image_id()
    except SlotImageError as error:
        LOG.error("no ID for the slot image: %s", error)
        return 1
    print(image_id)
    return 0


class Pool:
    """
    The slots of `run`, and how they stop. The first SIGINT or SIGTERM drains: no new runners, idle ones are
    deregistered, busy ones finish their job. A second one stops at once (see stop_now()).
    """

    def __init__(self, config: Config, slots: List[Slot], draining: threading.Event):
        """
        :param config: the host's settings.
        :param slots: the slots, not started yet, which share draining.
        :param draining: set once the slots are to drain.
        """
        self.config = config
        self.slots = slots
        self.draining = draining
        # The signals received, in order: on_signal() records them, and serve() acts on them.
        self.signals: List[int] = []
        # A byte written to wake_writer ends serve()'s wait on wake_reader at once (see wake()).
        self.wake_reader, self.wake_writer = socket.socketpair()
        self.wake_reader.setblocking(False)
        self.wake_writer.setblocking(False)
        # The wakeup fd and the SIGINT and SIGTERM handlers install_signal_handlers() replaced, for close().
        self.replaced: Optional[tuple] = None
        # A slot's thread ended on an error it can't retry: serve() returns 1.
        self.failed = False

    def install_signal_handlers(self) -> None:
        """
        Sends SIGINT and SIGTERM to on_signal(). A signal also writes to wake_writer as it arrives (the wakeup fd):
        Windows doesn't interrupt serve()'s wait for one, so its handler would run only once the wait was over.
        """
        self.replaced = (
            signal.set_wakeup_fd(self.wake_writer.fileno()),
            signal.signal(signal.SIGINT, self.on_signal),
            signal.signal(signal.SIGTERM, self.on_signal),
        )

    def close(self) -> None:
        """
        Once serve() has returned: puts back what install_signal_handlers() replaced, so that a signal stops runnerd
        as it would any program, and closes the wake-up socket.
        """
        if self.replaced is not None:
            wakeup_fd, on_sigint, on_sigterm = self.replaced
            signal.set_wakeup_fd(wakeup_fd)
            signal.signal(signal.SIGINT, on_sigint)
            signal.signal(signal.SIGTERM, on_sigterm)
            self.replaced = None
        self.wake_reader.close()
        self.wake_writer.close()

    def on_signal(self, signum: int, _frame: Optional[FrameType]) -> None:
        """
        SIGINT and SIGTERM: records the signal, and wakes serve(), which acts on it. Python runs this between any two
        bytecodes of the main thread, perhaps while that thread holds a lock, so it takes none and logs nothing.

        :param signum: the signal.
        """
        self.signals.append(signum)
        self.wake()

    def wake(self) -> None:
        """Ends serve()'s wait at once, or its next one."""
        # A full socket (BlockingIOError) already holds a wake-up.
        with contextlib.suppress(OSError):
            self.wake_writer.send(b"\0")

    def wait(self, seconds: float) -> None:
        """
        Waits that long, or until wake().

        :param seconds: the longest wait.
        """
        readable, _, _ = select.select([self.wake_reader], [], [], seconds)
        if readable:
            with contextlib.suppress(BlockingIOError):
                while self.wake_reader.recv(4096):
                    continue

    def drain(self) -> None:
        """Drains the slots, and releases their idle runners in the background."""
        self.draining.set()
        threading.Thread(target=self.release_idle, daemon=True).start()

    def stop_now(self) -> None:
        """
        Ends every runner's session and the slots' waits on their runners, without waiting for a slot that is
        restoring, booting or stopping its VM: its thread ends with the process.

        The VMs aren't stopped, and ending a multipass exec session doesn't end the runner in the slot: a job in
        progress can run on, unwatched, until the next run stops and restores every slot before it serves.
        """
        self.draining.set()
        for slot in self.slots:
            slot.kill()

    def release_idle(self) -> None:
        """Deregisters every slot's runner that no job has reached yet. A slot GitHub fails for is logged."""
        for slot in self.slots:
            try:
                slot.release_if_idle()
            except GitHubError:
                LOG.exception("[%s] could not release its runner", slot.slot)

    def watch_power(self) -> None:
        """
        On a Mac that serves only on AC power, in a thread of its own until draining: releases the idle runners when
        it goes on battery. Here, neither a slow pmset nor GitHub can keep serve() from a signal.
        """
        was_on_ac = True
        while not self.draining.wait(POWER_POLL_SECONDS):
            now_on_ac = on_ac_power()
            if was_on_ac and not now_on_ac and not self.draining.is_set():
                LOG.info("on battery: releasing idle runners")
                self.release_idle()
            was_on_ac = now_on_ac

    def crashed(self) -> List[str]:
        """
        :return: the slots whose thread has ended on an error the slot can't retry, which
            UncaughtErrors.log_in_thread() logged.
        """
        return [slot.slot for slot in self.slots if not slot.is_alive() and not slot.ended_cleanly]

    def serve(self) -> int:
        """
        Starts the slots, and waits until they have all stopped after draining, or a second signal.

        Nothing here waits on GitHub, pmset or a slot: they run in threads of their own (watch_power(), release_idle()),
        and a signal ends the wait between two checks. A second signal returns at once.

        :return: 0, or 1 when a slot stopped on an error it can't retry: launchd, the scheduled task or systemd then
            starts runnerd again.
        """
        for slot in self.slots:
            slot.start()
        if self.config.require_ac_power:
            threading.Thread(target=self.watch_power, name="power", daemon=True).start()
        while True:
            # Two signals that came at once still drain first: idle runners are released in the background.
            if self.signals and not self.draining.is_set():
                LOG.info("signal %d: draining (busy runners finish their job; again to stop now)", self.signals[0])
                self.drain()
            if len(self.signals) >= 2:
                busy = [slot.slot for slot in self.slots if slot.is_alive()]
                LOG.info("signal %d: stopping now, without waiting for %s", self.signals[1], ", ".join(busy) or "-")
                self.stop_now()
                break
            crashed = self.crashed()
            if crashed and not self.failed:
                LOG.error("%s stopped on an unexpected error: draining, to exit and be restarted", ", ".join(crashed))
                self.failed = True
                if not self.draining.is_set():
                    self.drain()
            if not any(slot.is_alive() for slot in self.slots):
                break
            self.wait(DRAIN_POLL_SECONDS if self.draining.is_set() else SLOT_POLL_SECONDS)
        # A slot that crashed after the last check: the loop above ends once no slot is alive.
        if self.crashed():
            self.failed = True
        return 1 if self.failed else 0


def run(config: Config, multipass: Multipass) -> int:
    """
    Keeps every slot serving jobs until stopped (see Pool). On Linux, not without the slots' firewall rules (see
    SlotRules).

    :return: Pool.serve()'s exit code.
    :raises SlotRulesError: on Linux, when the slots' firewall rules aren't loaded as they ship, or nft can't say.
        Nothing has started by then: no slot, no multipass command, no call to GitHub.
    """
    if sys.platform.startswith("linux"):
        SlotRules().check()
    github = GitHub(config)
    if sys.platform == "win32":
        multipass.recover_slots = config.slot_names()
        multipass.hyperv = True
        multipass.dynamic_memory = config.dynamic_memory
    draining = threading.Event()
    leftovers = LeftoverRunners(config, github)
    pool = Pool(
        config, [Slot(name, config, multipass, github, draining, leftovers) for name in config.slot_names()], draining
    )

    if sys.platform == "darwin":
        # Keeps the Mac awake on AC power for as long as runnerd runs. A closed lid without an external display
        # still sleeps it; the slots then lose their jobs, which the workflows rerun.
        subprocess.Popen(["/usr/bin/caffeinate", "-s", "-w", str(os.getpid())])  # pylint: disable=consider-using-with

    LOG.info("%d slots, labels %s", len(pool.slots), ",".join(config.labels))
    # In a thread of its own: right after boot GitHub may not answer yet, and the slots needn't wait for it.
    threading.Thread(target=leftovers.watch, args=(draining,), name="leftovers", daemon=True).start()
    if sys.platform == "win32":
        multipass.recover_if_not_answering()
    # Until now no slot has started, and a signal stops runnerd as it would any program, at once.
    pool.install_signal_handlers()
    try:
        return pool.serve()
    finally:
        pool.close()


def status(config: Config, multipass: Multipass) -> int:
    """
    Prints each slot's state, or absent.

    :return: 0.
    :raises MultipassError: when multipass can't list the instances; status doesn't report them all absent then.
    """
    states = multipass.states()
    for name in config.slot_names():
        print(f"{name:<20} {states.get(name, 'absent')}")
    return 0


def destroy(config: Config, multipass: Multipass) -> int:
    """
    Deletes and purges every slot.

    :return: 0.
    :raises MultipassError: when a slot can't be deleted.
    """
    for name in config.slot_names():
        multipass.delete(name)
        LOG.info("[%s] deleted", name)
    return 0


class UncaughtErrors:
    """
    Under the scheduled task there is no console: an exception nothing caught, in the main thread or another, must
    reach the log, with its traceback.
    """

    @classmethod
    def install(cls) -> None:
        """Makes sys.excepthook and threading.excepthook log."""
        sys.excepthook = cls.log
        threading.excepthook = cls.log_in_thread

    @staticmethod
    def log(exc_type: Type[BaseException], exc_value: BaseException, exc_traceback: Optional[TracebackType]) -> None:
        """
        sys.excepthook: logs an exception nothing caught, so that it reaches --log. runnerd then exits 1.

        :param exc_type: the exception's class.
        :param exc_value: the exception.
        :param exc_traceback: its traceback.
        """
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        LOG.critical("runnerd failed", exc_info=(exc_type, exc_value, exc_traceback))

    @staticmethod
    def log_in_thread(args: "threading.ExceptHookArgs") -> None:
        """
        threading.excepthook: logs an exception that ended a thread (a slot's, say), so that it reaches --log.

        :param args: the exception, its traceback, and the thread.
        """
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread is not None else "a thread"
        LOG.critical("%s failed", name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


def main() -> int:
    """
    The command line: runnerd.py build|run|status|destroy|slot-image|slot-image-id --config <host>.json.

    :return: the command's exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["build", "run", "status", "destroy", "slot-image", "slot-image-id"])
    parser.add_argument("--config", required=True, help="the host's JSON settings")
    parser.add_argument("--force", action="store_true", help="build: rebuild slots that exist")
    parser.add_argument("--output", help="slot-image: the file the image is written to")
    parser.add_argument("--debug", action="store_true", help="log every multipass command")
    parser.add_argument("--log", help="append the log to this file instead of standard output")
    args = parser.parse_args()
    if args.command != "slot-image" and args.output is not None:
        parser.error(f"{args.command} takes no --output: only slot-image writes an image")
    if args.command == "slot-image":
        if not args.output:
            parser.error("slot-image needs --output: the file the image is written to")
        # Before any file is opened, the log's too: so what is refused here is said on standard error.
        try:
            args.output, args.log = SlotImage.files(args.output, args.log, args.config)
        except SlotImageError as error:
            parser.exit(1, f"runnerd: no slot image: {error}\n")

    if args.log:
        handler: logging.Handler = logging.FileHandler(args.log, encoding="utf-8")
    elif args.command == "slot-image-id":
        # Its standard output is the ID's alone, with --debug too: what reads it takes the whole of it for the ID.
        handler = logging.StreamHandler(sys.stderr)
    else:
        handler = logging.StreamHandler(sys.stdout)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[handler],
    )
    UncaughtErrors.install()
    if args.command == "slot-image":
        return slot_image(args.config, args.output)
    config = Config(args.config)
    if args.command == "slot-image-id":
        return slot_image_id(config)
    multipass = Multipass(config.multipass)
    if args.command == "build":
        return build(config, multipass, args.force)
    if args.command == "run":
        try:
            return run(config, multipass)
        except SlotRulesError as error:
            LOG.error(
                "starting no slot: %s (runnerd-slot-rules.service loads the rules: see the README, Setup: Linux)", error
            )
            return 1
    return status(config, multipass) if args.command == "status" else destroy(config, multipass)


if __name__ == "__main__":
    sys.exit(main())
