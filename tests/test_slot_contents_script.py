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
from test_slot_contents import CONTENTS, RELEASE

import runnerd
from runnerd import CONTENTS_INSTALLED, SLOT_CONTENTS_SCRIPT, LastLine

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs the slot's script with bash stand-ins")

FINGERPRINT = RELEASE["key_fingerprint"]
OTHER = "0123456789ABCDEF0123456789ABCDEF01234567"
SUBKEY = "9FE16843E31B285D557D9EB0C850D381D74A5437"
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
    "apt-cache": """
[ "$1" = pkgnames ] && cat "$PKGNAMES" && exit 0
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
        # The packages apt knows, by name, one a line, as apt-cache pkgnames prints them.
        self.pkgnames = directory / "pkgnames"
        known = ["golang", "g++", "python3-virtualenv", "procps", "libzstd1", "nodejs"]
        self.pkgnames.write_text("".join(f"{name}\n" for name in known), encoding="utf-8")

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

    def run(self, document: object, without: str = "", **env: str) -> subprocess.CompletedProcess:
        """
        Runs the script on the document, as root runs it in a slot: python3 -I <script> <document>.

        :param document: the contents, as runnerd sends them; a string is sent as it is.
        :param without: a stand-in to leave out; PATH then holds the stand-ins alone, so that no program of the
            host's stands in for it.
        :param env: the stand-ins' settings: CURL_FAILS, APT_UPDATE_EXITS, APT_UPDATE_SAYS, APT_INSTALL_EXITS,
            APT_INSTALL_SAYS, DOCKER_FAILS.
        :return: the finished script.
        """
        path = f"{self.bin}{os.pathsep}{os.environ['PATH']}"
        if without:
            (self.bin / without).unlink()
            path = str(self.bin)
        self.calls.write_text("", encoding="utf-8")
        script = self.directory / "runnerd-slot-contents.py"
        script.write_text(SLOT_CONTENTS_SCRIPT.replace("/etc/apt/", f"{self.apt}/"), encoding="utf-8")
        data = self.directory / "runnerd-slot-contents.json"
        data.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        environment = dict(
            os.environ,
            PATH=path,
            CALLS=str(self.calls),
            PKGNAMES=str(self.pkgnames),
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

    @staticmethod
    def last_line(said: str) -> str:
        """
        :param said: a program's standard error.
        :return: its last line, which says what failed.
        """
        return said.strip().splitlines()[-1]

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
    assert slot.programs() == ["curl", "gpg", "gpg", "gpg", "apt-get", "apt-cache", "apt-get", "docker", "docker"]
    assert "infrahouse-release" in result.stdout


def test_the_last_line_says_that_the_contents_are_in(slot: Slot) -> None:
    """
    Once everything is installed, the script prints CONTENTS_INSTALLED, last and whole: what the slot image waits for
    before it takes the contents for installed. A script that fails doesn't print it.
    """
    result = slot.run(CONTENTS)
    assert result.returncode == 0, result.stderr
    assert LastLine.printed(result.stdout) == CONTENTS_INSTALLED
    failed = slot.run(CONTENTS, DOCKER_FAILS="postgres:18")
    assert failed.returncode == 1
    assert CONTENTS_INSTALLED not in failed.stdout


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
def test_a_key_whose_fingerprint_doesnt_match_fails_before_apt_trusts_it(
    slot: Slot, primaries: List[str], subkeys: Optional[Dict[str, str]], found: str
) -> None:
    """
    A key file whose one primary key isn't the config's fails the script, which names the repository, the key's URL
    and both fingerprints. Nothing is trusted: no keyring, no source, no apt, no docker.
    """
    slot.keys(*primaries, subkeys=subkeys)
    result = slot.run(CONTENTS)
    assert result.returncode == 1
    assert Slot.last_line(result.stderr) == (
        f"runnerd-slot-contents: repository infrahouse-release: its key has fingerprint {found}, not {FINGERPRINT} as "
        f"the config says (from {RELEASE['key_url']})"
    )
    assert not slot.keyring().exists() and not slot.source().exists()
    assert slot.programs() == ["curl", "gpg"]


def test_a_key_that_doesnt_download_names_the_repository(slot: Slot) -> None:
    """A key that doesn't download fails the script, which names the repository, the key's URL and curl's error."""
    result = slot.run(CONTENTS, CURL_FAILS="1")
    assert result.returncode == 1
    assert Slot.last_line(result.stderr) == (
        "runnerd-slot-contents: repository infrahouse-release: its key didn't download: curl exited 6: curl: (6) "
        f"Could not resolve host: release-noble.infrahouse.com (from {RELEASE['key_url']})"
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
    cause = Slot.last_line(result.stderr)
    assert cause.startswith(
        "runnerd-slot-contents: apt-get update failed for repository infrahouse-release: apt-get exited 100: "
    )
    assert cause.endswith(" (https://release-noble.infrahouse.com/)")
    assert "Err:2 https://release-noble.infrahouse.com noble InRelease" in cause
    assert "apt-get" in slot.programs() and "docker" not in slot.programs()
    assert [call for call in slot.recorded() if "install" in call] == []


def test_a_package_apt_doesnt_know_is_named(slot: Slot) -> None:
    """
    A package apt knows no package of that exact name for fails the script, which names it, before apt-get install
    runs.
    """
    result = slot.run({"packages": ["golang", "nosuchpackage"]})
    assert result.returncode == 1
    assert Slot.last_line(result.stderr) == (
        "runnerd-slot-contents: package nosuchpackage: apt knows no package of that exact name"
    )
    assert slot.programs() == ["apt-get", "apt-cache"]


@pytest.mark.parametrize(
    "packages, cause",
    [
        # apt-get install would read these as a pattern, libzstd1's, and as golang to install.
        (["libzstd.", "golang+"], "package libzstd.: apt knows no package of that exact name, nor golang+"),
        (["golang", "g+"], "package g+: apt knows no package of that exact name"),
    ],
)
def test_a_name_apt_would_read_as_more_than_a_name_is_refused(slot: Slot, packages: List[str], cause: str) -> None:
    """
    A name apt-get install would read as a pattern, or as a package to install or remove, isn't the name of a package
    apt knows: the script refuses it before apt-get install runs, and names it.
    """
    result = slot.run({"packages": packages})
    assert result.returncode == 1
    assert Slot.last_line(result.stderr) == f"runnerd-slot-contents: {cause}"
    assert [call for call in slot.recorded() if "install" in call] == []


def test_a_name_with_plus_that_apt_knows_reaches_apt_as_it_is(slot: Slot) -> None:
    """g++ is the name of a package apt knows: it reaches apt-get install as it is, after --."""
    assert slot.run({"packages": ["g++"]}).returncode == 0
    install = [call for call in slot.recorded() if "install" in call][0]
    assert install[install.index("install") :] == ["install", "-y", "--", "g++"]


def test_apt_get_install_that_fails_says_why_before_the_packages(slot: Slot) -> None:
    """apt-get install that fails for another reason: its error comes first, then the packages, cut short."""
    said = "Reading package lists...\\nE: Unable to correct problems, you have held broken packages.\\n"
    packages = ["golang"] * 130
    result = slot.run({"packages": packages}, APT_INSTALL_EXITS="100", APT_INSTALL_SAYS=said)
    assert result.returncode == 1
    cause = Slot.last_line(result.stderr)
    assert cause.startswith(
        "runnerd-slot-contents: apt-get install failed: apt-get exited 100: E: Unable to correct problems, you have "
        "held broken packages. (packages: golang, golang"
    )
    assert cause.endswith("...)") and len(cause) < 400


def test_an_image_that_doesnt_pull_is_named(slot: Slot) -> None:
    """An image that doesn't pull fails the script, which names it, after the images before it have pulled."""
    image = CONTENTS["prepull_images"][1]
    result = slot.run(CONTENTS, DOCKER_FAILS=image)
    assert result.returncode == 1
    assert Slot.last_line(result.stderr) == (
        f"runnerd-slot-contents: image {image} didn't pull: docker exited 1: "
        "Error response from daemon: manifest unknown"
    )
    assert [call[-1] for call in slot.recorded() if call[0] == "docker"] == CONTENTS["prepull_images"]


def test_only_what_the_contents_name_runs(slot: Slot) -> None:
    """Without repositories no key is fetched; without packages or repositories apt isn't run; images alone: docker."""
    assert slot.run({"packages": ["golang"]}).returncode == 0
    assert slot.programs() == ["apt-get", "apt-cache", "apt-get"]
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
        {"packages": ["procps-"]},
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
    assert Slot.last_line(result.stderr).startswith("runnerd-slot-contents: ")
    assert slot.programs() == []
    assert not (slot.directory / "PWNED").exists() and not pathlib.Path("PWNED").exists()
    assert not list((slot.apt / "keyrings").iterdir()) and not list((slot.apt / "sources.list.d").iterdir())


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


def test_a_missing_program_is_named(slot: Slot) -> None:
    """A program that isn't there fails the script with a named error: what was done, the program, and why."""
    result = slot.run({"apt_repositories": [RELEASE]}, without="curl")
    assert result.returncode == 1
    assert Slot.last_line(result.stderr) == (
        "runnerd-slot-contents: repository infrahouse-release: its key didn't download: could not run curl: No such "
        f"file or directory (from {RELEASE['key_url']})"
    )
    assert slot.programs() == []


class Deb822Writer:  # pylint: disable=too-few-public-methods
    """The script's Deb822 class, loaded from SLOT_CONTENTS_SCRIPT, with its error."""

    def __init__(self, directory: pathlib.Path) -> None:
        """
        :param directory: where the script goes, to be loaded.
        """
        script = directory / "runnerd-slot-contents.py"
        script.write_text(SLOT_CONTENTS_SCRIPT, encoding="utf-8")
        loaded = runpy.run_path(str(script), run_name="slot_contents")
        self.deb822 = loaded["Deb822"]
        self.error = loaded["ContentsError"]


@pytest.fixture(name="writer")
def fixture_writer(tmp_path: pathlib.Path) -> Deb822Writer:
    """
    :return: the script's deb822 writer.
    """
    return Deb822Writer(tmp_path)


def test_the_source_writer_writes_a_field_a_line(writer: Deb822Writer) -> None:
    """A source is a line per field, its values apart by a space."""
    text = writer.deb822().field("Types", "deb").field("Components", "main", "universe").text()
    assert text == "Types: deb\nComponents: main universe\n"


@pytest.mark.parametrize(
    "name, values",
    [
        ("URIs", ["https://example.com/\nTypes: deb"]),
        ("URIs", ["https://example.com/ https://evil.example.com/"]),
        ("Components", ["main", "universe\nSigned-By: /etc/apt/trusted.gpg"]),
        ("Components", ["main universe"]),
        ("Suites", ["noble\n\nTypes: deb"]),
        ("Suites", ["noble\t"]),
        ("Suites", [""]),
        ("Suites", [7]),
        ("Suites", []),
        ("Signed-By\nURIs", ["/etc/apt/keyrings/x.gpg"]),
        ("Signed By", ["/etc/apt/keyrings/x.gpg"]),
    ],
)
def test_the_source_writer_refuses_what_isnt_one_token(writer: Deb822Writer, name: str, values: List[object]) -> None:
    """
    The writer itself refuses a value with whitespace, a newline or nothing in it, one that would add a field or a
    source, and a field name that isn't a word, whatever checked the values before it.
    """
    with pytest.raises(writer.error):
        writer.deb822().field(name, *values)


class FakeMultipass:  # pylint: disable=too-few-public-methods
    """Multipass.run, for SlotContents.install: the transfers succeed, and the script says what the test gives it."""

    def __init__(self, stderr: str) -> None:
        """
        :param stderr: what the script says on its standard error; it exits 1.
        """
        self.stderr = stderr

    def run(self, *args: str, **_options: object) -> subprocess.CompletedProcess:
        """
        :param args: the multipass command.
        :return: success for a transfer; the script's failure for an exec.
        """
        if args[0] == "exec":
            return subprocess.CompletedProcess(list(args), 1, "", self.stderr)
        return subprocess.CompletedProcess(list(args), 0, "", "")


@pytest.mark.parametrize(
    "document, kept",
    [
        ({"packages": ["golang"] * 130 + ["nosuchpackage-runnerd"]}, ["package nosuchpackage-runnerd", "exact name"]),
        (
            {
                "apt_repositories": [
                    {**RELEASE, "key_url": "https://release-noble.infrahouse.com/" + "k/" * 500 + "key"}
                ]
            },
            [f"fingerprint {OTHER}, not {FINGERPRINT}"],
        ),
    ],
)
def test_the_host_error_keeps_what_failed(slot: Slot, document: dict, kept: List[str]) -> None:
    """
    With a long list of packages, or a long key URL, the error runnerd raises on the host still names what failed: the
    script says it first, and the host keeps the start of its last line.
    """
    slot.keys(OTHER)
    said = slot.run(document).stderr
    contents = runnerd.SlotContents.from_config(document)
    with pytest.raises(runnerd.SlotContentsError) as raised:
        contents.install(FakeMultipass(said), "mac-1", 600)
    for text in kept:
        assert text in str(raised.value)


@pytest.mark.parametrize(
    "first, second",
    [
        # Two long URLs that differ only at their end, past where an error cuts a line.
        ("https://example.com/" + "a/" * 110 + "first/", "https://example.com/" + "a/" * 110 + "second/"),
        # One URL the beginning of the other.
        ("https://example.com/", "https://example.com/second/"),
    ],
)
def test_the_repository_that_doesnt_answer_is_named_whatever_its_urls_length(
    slot: Slot, first: str, second: str
) -> None:
    """
    apt-get update fails for one of two repositories whose URLs share their beginning: the script names that one, and
    only that one, from apt's whole error lines, before it cuts them for the error it prints.
    """
    repositories = [
        {**RELEASE, "name": "first", "url": first},
        {**RELEASE, "name": "second", "url": second},
    ]
    said = (
        f"Hit:1 {first.rstrip('/')} noble InRelease\\n"
        f"Err:2 {second.rstrip('/')} noble InRelease\\n"
        f"E: Failed to fetch {second}dists/noble/InRelease  Could not resolve 'example.com'\\n"
    )
    result = slot.run({"apt_repositories": repositories}, APT_UPDATE_EXITS="100", APT_UPDATE_SAYS=said)
    assert result.returncode == 1
    cause = Slot.last_line(result.stderr)
    assert cause.startswith("runnerd-slot-contents: apt-get update failed for repository second: apt-get exited 100: ")
    assert "repository first" not in cause
