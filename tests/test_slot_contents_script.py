"""
Tests for the script that installs a pool's contents in a slot, SLOT_CONTENTS_SCRIPT, run as a slot runs it: with
python3 -I, as root, and curl, gpg, apt-get and docker on PATH. Here those four are stand-ins that record their
arguments and touch nothing, and /etc/apt is a directory of the test's own.

The stand-ins are bash scripts: on Windows these tests are skipped. The script runs in the slots, never on a host.
"""

import json
import os
import pathlib
import runpy
import stat
import subprocess
import sys
from typing import Dict, List, Optional

import pytest

import runnerd
from runnerd import SLOT_CONTENTS_SCRIPT

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs the slot's script with bash stand-ins")

FINGERPRINT = "F251F649638B680236DCF9BB8FF1CE88CA0D5F6D"
OTHER = "0123456789ABCDEF0123456789ABCDEF01234567"
SUBKEY = "9FE16843E31B285D557D9EB0C850D381D74A5437"
RELEASE = {
    "name": "infrahouse-release",
    "url": "https://release-noble.infrahouse.com/",
    "suite": "noble",
    "components": ["main"],
    "key_url": "https://release-noble.infrahouse.com/DEB-GPG-KEY-release-noble.infrahouse.com",
    "key_fingerprint": FINGERPRINT,
}
CONTENTS = {
    "apt_repositories": [RELEASE],
    "packages": ["golang", "g++", "python3-virtualenv"],
    "prepull_images": ["postgres:18", "registry.example.com:5000/team/app@sha256:" + "0" * 64],
}
# Between a recorded call's arguments: the values never hold it.
SEPARATOR = "\x1f"
# The stand-ins. Each records its name and arguments as a line of calls; apt-get records DEBIAN_FRONTEND as well.
STAND_INS = {
    "curl": """
out=""; prev=""
for arg in "$@"; do [ "$prev" = --output ] && out=$arg; prev=$arg; done
if [ -n "${CURL_FAILS:-}" ]; then echo "curl: (6) Could not resolve host: release-noble.infrahouse.com" >&2; exit 6; fi
cp "$KEY" "$out"
""",
    "gpg": """
for arg in "$@"; do
    case "$arg" in
        --show-keys) cat "$LISTING"; exit 0 ;;
        --import) exit 0 ;;
        --export) printf 'exported %s' "${@: -1}"; exit 0 ;;
    esac
done
exit 2
""",
    "apt-get": """
echo "DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-}" >> "$CALLS"
for arg in "$@"; do
    case "$arg" in
        update) printf '%b' "${APT_UPDATE_SAYS:-}"; exit "${APT_UPDATE_EXITS:-0}" ;;
        install) printf '%b' "${APT_INSTALL_SAYS:-}"; exit "${APT_INSTALL_EXITS:-0}" ;;
    esac
done
exit 64
""",
    "docker": """
for image in ${DOCKER_FAILS:-}; do
    if [ "${@: -1}" = "$image" ]; then echo "Error response from daemon: manifest unknown" >&2; exit 1; fi
done
echo "pulled ${@: -1}"
""",
}


class Slot:
    """A slot's /etc/apt, the stand-ins on PATH, and the script, in a directory of the test's own."""

    def __init__(self, directory: pathlib.Path) -> None:
        """
        :param directory: where everything goes.
        """
        self.directory = directory
        self.apt = directory / "etc" / "apt"
        (self.apt / "keyrings").mkdir(parents=True)
        (self.apt / "sources.list.d").mkdir()
        self.calls = directory / "calls"
        self.key = directory / "release.key"
        self.key.write_text("-----BEGIN PGP PUBLIC KEY BLOCK-----\n", encoding="utf-8")
        self.listing = directory / "listing"
        self.bin = directory / "bin"
        self.bin.mkdir()
        for name, body in STAND_INS.items():
            program = self.bin / name
            record = f'(IFS=$\'{SEPARATOR}\'; echo "{name}{SEPARATOR}$*") >> "$CALLS"\n'
            program.write_text("#!/bin/bash\n" + record + body, encoding="utf-8")
            program.chmod(0o755)
        self.keys(FINGERPRINT)

    def keys(self, *primaries: str, subkeys: Optional[Dict[str, str]] = None) -> None:
        """
        What gpg --show-keys --with-colons prints for the key file: a primary key with each fingerprint, and a subkey.

        :param primaries: the primary keys' fingerprints.
        :param subkeys: by primary, its subkey's fingerprint; SUBKEY if left out.
        """
        lines = []
        for primary in primaries:
            lines += [
                f"pub:-:4096:1:{primary[-16:]}:1783192015:2098552015::-:::scESC::::::23::0:",
                f"fpr:::::::::{primary}:",
                "uid:-::::1783192015::814ACC1FFBC41A7C95BC1F5C0E970E15107A018C::InfraHouse Packager::::::::::0:",
                f"sub:-:4096:1:{SUBKEY[-16:]}:1783192015:2098552015:::::e::::::23:",
                f"fpr:::::::::{(subkeys or {}).get(primary, SUBKEY)}:",
            ]
        self.listing.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(self, document: object, **env: str) -> subprocess.CompletedProcess:
        """
        Runs the script on the document, as root runs it in a slot: python3 -I <script> <document>.

        :param document: the contents, as runnerd sends them; a string is sent as it is.
        :param env: the stand-ins' settings: CURL_FAILS, APT_UPDATE_EXITS, APT_UPDATE_SAYS, APT_INSTALL_EXITS,
            APT_INSTALL_SAYS, DOCKER_FAILS.
        :return: the finished script.
        """
        self.calls.write_text("", encoding="utf-8")
        script = self.directory / "runnerd-slot-contents.py"
        script.write_text(SLOT_CONTENTS_SCRIPT.replace("/etc/apt/", f"{self.apt}/"), encoding="utf-8")
        data = self.directory / "runnerd-slot-contents.json"
        data.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        environment = dict(
            os.environ,
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            CALLS=str(self.calls),
            KEY=str(self.key),
            LISTING=str(self.listing),
            **env,
        )
        environment.pop("DEBIAN_FRONTEND", None)
        return subprocess.run(
            [sys.executable, "-I", str(script), str(data)],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def recorded(self) -> List[List[str]]:
        """
        :return: each stand-in's call, its name and arguments, in order; apt-get's DEBIAN_FRONTEND as a call of its own.
        """
        lines = self.calls.read_text(encoding="utf-8").splitlines()
        return [line.split(SEPARATOR) for line in lines]

    def programs(self) -> List[str]:
        """
        :return: the stand-ins called, by name, in order.
        """
        return [call[0] for call in self.recorded() if not call[0].startswith("DEBIAN_FRONTEND")]

    def keyring(self) -> pathlib.Path:
        """
        :return: the release repository's keyring, where the script puts it.
        """
        return self.apt / "keyrings" / "runnerd-infrahouse-release.gpg"

    def source(self) -> pathlib.Path:
        """
        :return: the release repository's source, where the script puts it.
        """
        return self.apt / "sources.list.d" / "runnerd-infrahouse-release.sources"


@pytest.fixture(name="slot")
def fixture_slot(tmp_path: pathlib.Path) -> Slot:
    """
    :return: a slot's /etc/apt and the stand-ins, in tmp_path.
    """
    return Slot(tmp_path)


def last_line(said: str) -> str:
    """
    :param said: a program's standard error.
    :return: its last line, which says what failed.
    """
    return said.strip().splitlines()[-1]


def test_a_key_whose_fingerprint_matches_is_trusted_for_its_source_alone(slot: Slot) -> None:
    """
    The key is downloaded, its one primary key's fingerprint is the config's, and only then is that key exported into
    the repository's own keyring, which its source, and nothing else, names in Signed-By. Then apt updates and installs
    the packages, and docker pulls each image: each value is an argument of its own.
    """
    result = slot.run(CONTENTS)
    assert result.returncode == 0, result.stderr
    calls = slot.recorded()
    curl = calls[0]
    assert curl[0] == "curl" and curl[-1] == RELEASE["key_url"] and "=https" in curl
    gpg = [call for call in calls if call[0] == "gpg"]
    assert ["--show-keys" in gpg[0], "--import" in gpg[1], gpg[2][-2:] == ["--export", FINGERPRINT]] == [True] * 3
    assert slot.keyring().read_bytes() == f"exported {FINGERPRINT}".encode()
    assert stat.S_IMODE(slot.keyring().stat().st_mode) == 0o644
    assert slot.source().read_text(encoding="utf-8") == (
        "Types: deb\n"
        "URIs: https://release-noble.infrahouse.com/\n"
        "Suites: noble\n"
        "Components: main\n"
        f"Signed-By: {slot.keyring()}\n"
    )
    assert sorted(path.name for path in (slot.apt / "keyrings").iterdir()) == [slot.keyring().name]
    assert sorted(path.name for path in (slot.apt / "sources.list.d").iterdir()) == [slot.source().name]
    apt = [call for call in calls if call[0] == "apt-get"]
    assert apt[0][-2:] == ["update", "--error-on=any"]
    assert apt[1][apt[1].index("install") :] == ["install", "-y", "--", "golang", "g++", "python3-virtualenv"]
    assert all("DPkg::Lock::Timeout=300" in call for call in apt)
    assert [call for call in calls if call[0].startswith("DEBIAN_FRONTEND")] == [["DEBIAN_FRONTEND=noninteractive"]] * 2
    assert [call[1:] for call in calls if call[0] == "docker"] == [
        ["pull", "--quiet", "--", image] for image in CONTENTS["prepull_images"]
    ]
    assert slot.programs() == ["curl", "gpg", "gpg", "gpg", "apt-get", "apt-get", "docker", "docker"]
    assert "infrahouse-release" in result.stdout


@pytest.mark.parametrize(
    "primaries, subkeys, found",
    [
        ([OTHER], None, OTHER),
        # The config's fingerprint is a subkey's: only a primary key's counts.
        ([OTHER], {OTHER: FINGERPRINT}, OTHER),
        # Two primary keys, one of them the config's: the file must hold the one key, and nothing more.
        ([FINGERPRINT, OTHER], None, f"{FINGERPRINT}, {OTHER}"),
        ([], None, "none"),
    ],
)
def test_a_key_whose_fingerprint_doesnt_match_fails_before_apt_trusts_it(slot, primaries, subkeys, found) -> None:
    """
    A key file whose one primary key isn't the config's fails the script, which names the repository, the key's URL
    and both fingerprints. Nothing is trusted: no keyring, no source, no apt, no docker.
    """
    slot.keys(*primaries, subkeys=subkeys)
    result = slot.run(CONTENTS)
    assert result.returncode == 1
    assert last_line(result.stderr) == (
        f"runnerd-slot-contents: repository infrahouse-release: its key from {RELEASE['key_url']} has fingerprint "
        f"{found}, not {FINGERPRINT} as the config says"
    )
    assert not slot.keyring().exists() and not slot.source().exists()
    assert slot.programs() == ["curl", "gpg"]


def test_a_key_that_doesnt_download_names_the_repository(slot: Slot) -> None:
    """A key that doesn't download fails the script, which names the repository, the key's URL and curl's error."""
    result = slot.run(CONTENTS, CURL_FAILS="1")
    assert result.returncode == 1
    assert last_line(result.stderr) == (
        f"runnerd-slot-contents: repository infrahouse-release: its key didn't download from {RELEASE['key_url']} "
        "(curl exited 6): curl: (6) Could not resolve host: release-noble.infrahouse.com"
    )
    assert slot.programs() == ["curl"]
    assert not slot.source().exists()


def test_a_repository_that_doesnt_answer_is_named(slot: Slot) -> None:
    """apt-get update fails on any source that doesn't answer, and the script names the repository whose it is."""
    said = (
        "Hit:1 http://archive.ubuntu.com/ubuntu noble InRelease\\n"
        "Err:2 https://release-noble.infrahouse.com noble InRelease\\n"
        "  Could not resolve 'release-noble.infrahouse.com'\\n"
        "E: Failed to fetch https://release-noble.infrahouse.com/dists/noble/InRelease  Could not resolve\\n"
        "E: Some index files failed to download. They have been ignored, or old ones used instead.\\n"
    )
    result = slot.run(CONTENTS, APT_UPDATE_EXITS="100", APT_UPDATE_SAYS=said)
    assert result.returncode == 1
    cause = last_line(result.stderr)
    assert cause.startswith(
        "runnerd-slot-contents: apt-get update failed for repository infrahouse-release "
        "(https://release-noble.infrahouse.com/) (apt-get exited 100): "
    )
    assert "Err:2 https://release-noble.infrahouse.com noble InRelease" in cause
    assert "apt-get" in slot.programs() and "docker" not in slot.programs()
    assert [call for call in slot.recorded() if "install" in call] == []


def test_a_package_apt_doesnt_know_is_named(slot: Slot) -> None:
    """apt-get install failing for a package it doesn't know fails the script, with apt's error, which names it."""
    said = "Reading package lists...\\nBuilding dependency tree...\\nE: Unable to locate package nosuchpackage\\n"
    result = slot.run({"packages": ["golang", "nosuchpackage"]}, APT_INSTALL_EXITS="100", APT_INSTALL_SAYS=said)
    assert result.returncode == 1
    assert last_line(result.stderr) == (
        "runnerd-slot-contents: apt-get install failed for the packages golang, nosuchpackage (apt-get exited 100): "
        "E: Unable to locate package nosuchpackage"
    )
    assert slot.programs() == ["apt-get", "apt-get"]


def test_an_image_that_doesnt_pull_is_named(slot: Slot) -> None:
    """An image that doesn't pull fails the script, which names it, after the images before it have pulled."""
    image = CONTENTS["prepull_images"][1]
    result = slot.run(CONTENTS, DOCKER_FAILS=image)
    assert result.returncode == 1
    assert last_line(result.stderr) == (
        f"runnerd-slot-contents: image {image} didn't pull (docker exited 1): "
        "Error response from daemon: manifest unknown"
    )
    assert [call[-1] for call in slot.recorded() if call[0] == "docker"] == CONTENTS["prepull_images"]


def test_only_what_the_contents_name_runs(slot: Slot) -> None:
    """Without repositories no key is fetched; without packages or repositories apt isn't run; images alone: docker."""
    assert slot.run({"packages": ["golang"]}).returncode == 0
    assert slot.programs() == ["apt-get", "apt-get"]
    assert slot.run({"prepull_images": ["postgres:18"]}).returncode == 0
    assert slot.programs() == ["docker"]
    assert slot.run({"apt_repositories": [RELEASE]}).returncode == 0
    assert slot.programs() == ["curl", "gpg", "gpg", "gpg", "apt-get"]


@pytest.mark.parametrize(
    "document",
    [
        {"packages": ["golang;touch PWNED"]},
        {"packages": ["$(touch PWNED)"]},
        {"packages": ["golang\nnodejs"]},
        {"packages": ["-oAPT::Get::AllowUnauthenticated=true"]},
        {"packages": "golang"},
        {"prepull_images": ["postgres:18 `touch PWNED`"]},
        {"prepull_images": ["--all-tags"]},
        {"apt_repositories": [{**RELEASE, "url": "https://example.com/\nTypes: deb"}]},
        {"apt_repositories": [{**RELEASE, "components": ["main\nSigned-By: /etc/apt/trusted.gpg"]}]},
        {"apt_repositories": [{**RELEASE, "suite": "noble main"}]},
        {"apt_repositories": [{**RELEASE, "key_url": "https://example.com/key'; touch PWNED; '"}]},
        {"apt_repositories": [{**RELEASE, "key_fingerprint": FINGERPRINT[-16:]}]},
        {"apt_repositories": [{**RELEASE, "name": "../../trusted.gpg.d/x"}]},
        {"apt_repositories": [{**RELEASE, "signed_by": "/etc/apt/trusted.gpg"}]},
        {"apt_repositories": [RELEASE, RELEASE]},
        {"apt_repositories": [RELEASE], "keys": [FINGERPRINT]},
        ["golang"],
        "{not json",
    ],
)
def test_the_script_checks_the_values_again(slot: Slot, document: object) -> None:
    """
    A document that the config's check would have refused is refused in the slot too, before anything runs: the values
    are data there as well, whatever reached the file.
    """
    result = slot.run(document)
    assert result.returncode == 1
    assert last_line(result.stderr).startswith("runnerd-slot-contents: ")
    assert slot.programs() == []
    assert not (slot.directory / "PWNED").exists() and not pathlib.Path("PWNED").exists()
    assert list((slot.apt / "keyrings").iterdir()) == [] and list((slot.apt / "sources.list.d").iterdir()) == []


def test_the_script_removes_its_files_once_it_succeeds(slot: Slot) -> None:
    """On success the script and its document go: the snapshot keeps neither."""
    assert slot.run({"prepull_images": ["postgres:18"]}).returncode == 0
    assert not (slot.directory / "runnerd-slot-contents.json").exists()
    assert not (slot.directory / "runnerd-slot-contents.py").exists()


def test_the_script_checks_what_the_config_checks(tmp_path: pathlib.Path) -> None:
    """The script's forms are runnerd's own, pattern for pattern: the two checks can't drift apart."""
    script = tmp_path / "runnerd-slot-contents.py"
    script.write_text(SLOT_CONTENTS_SCRIPT, encoding="utf-8")
    loaded = runpy.run_path(str(script), run_name="slot_contents")
    pairs = {
        "PACKAGE": runnerd.CONTENTS_PACKAGE,
        "IMAGE": runnerd.CONTENTS_IMAGE,
        "URL": runnerd.CONTENTS_URL,
        "WORD": runnerd.CONTENTS_WORD,
        "NAME": runnerd.CONTENTS_NAME,
        "FINGERPRINT": runnerd.CONTENTS_FINGERPRINT,
    }
    for name, pattern in pairs.items():
        assert loaded[name].pattern == pattern.pattern, name
    assert loaded["IMAGE_LENGTH"] == runnerd.CONTENTS_IMAGE_LENGTH
    assert loaded["REPOSITORY_KEYS"] == set(runnerd.AptRepository._fields)
