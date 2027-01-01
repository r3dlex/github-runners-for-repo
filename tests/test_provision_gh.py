"""Tests for the GitHub CLI install in the host provisioning script.

scripts/provision-host.sh has to put `gh` on the self-hosted Linux runners:
the GitHub-hosted `ubuntu-24.04` images ship it, a bare Colima VM does not,
and a workflow that calls `gh api` then dies with "gh: command not found"
(exit code 127) while the runner itself looks healthy.

The script is SOURCED by these tests, not executed, so the install can be
driven against a sandbox with a stubbed `curl` instead of against the host:
the release API and the release tarball are served from the sandbox, and
the install lands in a temporary directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import io
import re
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "github_runners_for_repo"
    / "scripts"
    / "provision-host.sh"
)

VERSION = "2.103.3"
ARCH = "arm64"
ASSET = f"gh_{VERSION}_linux_{ARCH}.tar.gz"

# The checksum file of the pinned release, as this repository records it.
# The script pins the digest of THIS file, so the chain is: the digest
# the script records, the file the repository records, and the digest of
# that file.
CHECKSUMS_FILE = SCRIPT.parent / f"gh_{VERSION}_checksums.txt"


# The identities the fixtures use. They are SYNTHETIC on purpose.
#
# The suite has to prove the same thing on every host: a laptop, a host
# where the tests run as root, and a container. A fixture built out of
# "the user that runs the test" does not: the provisioning DELIBERATELY
# treats a root-owned runner home as "not a runner user" (root bypasses
# the mode bits, so a check that ran as root would prove nothing), so on
# a host where the tests run as root the runner home a fixture builds
# becomes root-owned, the runner user disappears, and the script takes
# the other branch. The suite was green on a laptop and red on the
# fleet's containerised runners for exactly that reason.
#
# The names are synthetic for a second reason: a name the host happens
# to have — a "runner" account, an "alice" — would be resolved against
# the host's own passwd database, and the test would answer differently
# on another host.
RUNNER_USER = "runneruser"
INVOKING_USER = "provisioner"
ROOT_USER = "root"

# The uid and gid the synthetic identities get. Root is 0 — the script
# reads the uid to tell a root host from an ordinary one — and everybody
# else is an ordinary account.
ROOT_UID = "0"
USER_UID = "1000"


# The release the script installs when nothing else is asked for, and the
# digest upstream publishes for its arm64 asset. The script records that
# digest, so the download is checked against a constant the repository
# controls instead of against a checksum file that arrives from the same
# origin as the tarball.
PINNED_VERSION = "v2.103.3"
PINNED_ARM64_SHA256 = "ee32df2323c8847f5fac6cb6b4b69ca75828e9329a8f22f677021f7b3306ce63"
PINNED_AMD64_SHA256 = "4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d"
# sha256 of bin/gh inside the official v2.103.3 linux tarballs, not of the
# tarballs themselves. A version string is not this pin.
PINNED_ARM64_BINARY_SHA256 = "a82a52e1bbe05bcd485f8cbbd5aa67e11a76fce6bdad394a2d179e1c24cfe367"
PINNED_AMD64_BINARY_SHA256 = "b768184570b12536be4ac1528893f6340d1c6a7b40b56ad45bca9cd0e87ad34d"

# The release payload the GitHub API returns for cli/cli/releases/latest.
RELEASE_API = {
    "tag_name": f"v{VERSION}",
    "name": VERSION,
    "assets": [{"name": ASSET}],
}

# A `curl` stub: it serves the release payload for the API call and copies
# the release tarball for the download. Every call is logged so a test can
# assert that a second run does not download anything again.
CURL_STUB = """#!/usr/bin/env bash
set -euo pipefail
url=""
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
printf '%s\\n' "$url" >> "$STUB_CALL_LOG"
case "$url" in
  *api.github.com*)
    if [ -n "${STUB_API_FAILS:-}" ]; then
      printf 'api unreachable\\n' >&2
      exit 22
    fi
    cat "$STUB_API_JSON"
    ;;
  *checksums.txt*)
    if [ -z "${STUB_CHECKSUMS:-}" ]; then
      printf 'not found\\n' >&2
      exit 22
    fi
    cat "$STUB_CHECKSUMS" > "$out"
    ;;
  *archgate*)
    if [ -n "${STUB_ARCHGATE_TAR:-}" ]; then
      cat "$STUB_ARCHGATE_TAR" > "$out"
      exit 0
    fi
    printf 'not found\\n' >&2
    exit 22
    ;;
  *)
    if [ -n "${STUB_DOWNLOAD_FAILS:-}" ]; then
      printf 'download failed\n' >&2
      exit 22
    fi
    cat "$STUB_TARBALL" > "$out"
    ;;
esac
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_release_tarball(tmp_path: Path, arch: str = ARCH, version: str = VERSION) -> Path:
    """Build a fake `gh` release tarball with the upstream layout."""
    root = tmp_path / "release" / f"gh_{version}_linux_{arch}"
    bindir = root / "bin"
    bindir.mkdir(parents=True)
    binary = bindir / "gh"
    binary.write_text(f"#!/bin/sh\necho 'gh version {version} (2026-01-01)'\n")
    binary.chmod(0o755)
    tarball = tmp_path / f"gh_{version}_linux_{arch}.tar.gz"
    with tarfile.open(tarball, "w:gz") as tar:
        tar.add(root, arcname=root.name)
    return tarball


def _serve_release(env: dict[str, str], tmp_path: Path, version: str, arch: str = ARCH) -> str:
    """Point the sandbox at a release the script has no recorded digest for.

    The tarball and the checksum file that describes it are the real
    thing as far as the script is concerned: the digest in the checksum
    file is the digest of the tarball the sandbox serves.
    """
    tarball = _write_release_tarball(tmp_path, arch, version)
    digest = _sha256(tarball)
    checksums = tmp_path / f"checksums-{version}.txt"
    checksums.write_text(f"{digest}  gh_{version}_linux_{arch}.tar.gz\n")
    env["STUB_TARBALL"] = str(tarball)
    env["STUB_CHECKSUMS"] = str(checksums)
    return digest


# The system binaries the provisioning script shells out to. The sandbox
# links exactly these into a private bin dir: whether the host happens to
# have node, gh, uv or python3 installed must not decide which branch the
# script takes or which binary it runs.
REQUIRED_BINARIES = (
    "bash",
    "cat",
    "chmod",
    "chown",
    # node_binary_major splits a --version string on dots with `cut`.
    "cut",
    "dirname",
    "env",
    "grep",
    # GNU tar shells out to a standalone gzip for `-z`; the bsdtar on macOS
    # has gzip built in, so a missing gzip is invisible on a laptop and
    # only shows up on the Linux runner as
    # "tar (child): gzip: Cannot exec: No such file or directory".
    "gzip",
    "head",
    "id",
    "install",
    "mkdir",
    "mktemp",
    "mv",
    "rm",
    "sed",
    "sh",
    "stat",
    "tar",
    # The .path file is folded into ONE colon-joined line with `tr`: the
    # runner reads it with `PATH=$(cat .path)`, and a newline is not a
    # separator. Without `tr` in the sandbox the fold silently produced
    # nothing, the old entries were lost, and the test that read the
    # file back saw only the new ones.
    "tr",
    "uname",
)

# The digest of the download has to be computed with a real sha256
# implementation. GNU coreutils ships sha256sum, the BSD tools ship
# shasum; the sandbox links whichever the host has.
SHA256_BINARIES = ("sha256sum", "shasum")

# Not every test needs them, but they are cheap when the host has them.
OPTIONAL_BINARIES = ("cp", "getent", "sudo", "tail", "xz")


def _curated_bin(tmp_path: Path) -> Path:
    """A bin dir that holds only the binaries the script needs.

    The host's own toolchain is left out on purpose. A runner with
    /usr/bin/node on PATH would otherwise make `command -v node` succeed,
    the provisioning would take its "node already present" branch, and
    the test would quietly stop testing the install at all.
    """
    sysbin = tmp_path / "sysbin"
    sysbin.mkdir(exist_ok=True)
    host_path = os.environ.get("PATH", "")
    for name in REQUIRED_BINARIES:
        target = shutil.which(name, path=host_path)
        assert target is not None, f"the sandbox needs {name} and this host does not have it"
        link = sysbin / name
        if not link.exists():
            link.symlink_to(target)
    sha256 = [name for name in SHA256_BINARIES if shutil.which(name, path=host_path)]
    assert sha256, "the sandbox needs sha256sum or shasum and this host has neither"
    for name in sha256:
        link = sysbin / name
        if not link.exists():
            link.symlink_to(shutil.which(name, path=host_path))
    for name in OPTIONAL_BINARIES:
        target = shutil.which(name, path=host_path)
        if target is None:
            continue
        link = sysbin / name
        if not link.exists():
            link.symlink_to(target)
    return sysbin


def _assert_sandbox_shape(
    env: dict[str, str], *, stubbed: tuple[str, ...], absent: tuple[str, ...]
) -> None:
    """Fail loudly when the sandbox can reach the host's toolchain.

    The stubs have to win, and the tools the tests must NOT see have to be
    out of reach. A host that breaks that shape would make the test
    silently test nothing, so it is an assertion and not a comment.
    """
    stub_dir = env["STUB_DIR"]
    for command in absent:
        found = shutil.which(command, path=env["PATH"])
        assert found is None, f"{command} must not be reachable in the sandbox, found {found}"
    for command in stubbed:
        found = shutil.which(command, path=env["PATH"])
        assert found is not None, f"the {command} stub is missing from the sandbox"
        assert found.startswith(stub_dir), f"{command} must resolve to the stub, found {found}"


# `tar` and `install` are wrapped so a test can prove that the install
# stops before the archive is unpacked and before the binary is written.
TAR_STUB = """#!/usr/bin/env bash
printf 'tar %s\\n' "$*" >> "$STUB_TAR_LOG"
exec "{real_tar}" "$@"
"""

INSTALL_STUB = """#!/usr/bin/env bash
printf 'install %s\\n' "$*" >> "$STUB_INSTALL_LOG"
exec "{real_install}" "$@"
"""

# A `chown` stub: it records the ownership it was asked to set and
# changes nothing.
#
# The sandbox cannot hand a file to root:root without root, and the
# ownership of a host-wide binary is exactly what the repair has to get
# right — so the ARGUMENTS are what the tests assert on.
CHOWN_STUB = """#!/usr/bin/env bash
printf 'chown %s\\n' "$*" >> "$STUB_CHOWN_LOG"
if [ -n "${STUB_CHOWN_FAILS:-}" ]; then
  printf 'chown: changing ownership: Operation not permitted\\n' >&2
  exit 1
fi
exit 0
"""


def _chown_users(calls: list[str]) -> list[str]:
    """Extract the user component from recorded `chown` invocations."""
    users: list[str] = []
    for call in calls:
        args = [tok for tok in call.split()[1:] if not tok.startswith("-")]
        if args:
            users.append(args[0].split(":", 1)[0])
    return users


# A `stat` stub for the sandbox.
#
# Two things about ownership cannot be shown by the real filesystem here:
# the dir that holds the host-wide gh is root-owned (the sandbox cannot
# create a root-owned directory), and a runner home belongs to the
# runner user (the sandbox cannot create a directory owned by another
# account either). The mode and the group stay real, so the write bits
# are still checked against the filesystem.
SANDBOX_STAT_STUB = """#!/usr/bin/env bash
format=""
target="${@: -1}"
for arg in "$@"; do
  case "$arg" in
    %*) format="$arg" ;;
  esac
done
case "$format" in
  %U | %Su)
    if [ -n "$target" ]; then
      case "$target" in
        "${STUB_NODE_ROOT_DIR:-}" | "${STUB_NODE_ROOT_DIR_REAL:-}" | \\
        "${STUB_GH_DIR:-}" | "${STUB_GH_DIR_REAL:-}" | "${STUB_GH_PATH:-}" | "${STUB_GH_PATH_REAL:-}")
          printf '%s\\n' "root"
          exit 0
          ;;
        *actions-runner*)
          if [ -n "${STUB_RUNNER_OWNER:-}" ]; then
            printf '%s\\n' "$STUB_RUNNER_OWNER"
            exit 0
          fi
          ;;
      esac
    fi
    ;;
esac
exec "{real_stat}" "$@"
"""


# A `getent` stub: the sandbox's own passwd database, and nothing else.
#
# The provisioning resolves a runner user's home and shell from the
# passwd entry (getent first, the tilde only as a fallback). A name the
# database does not hold has to be "no such user" — exactly as getent
# reports it — so a user the host happens to have cannot leak into the
# answer and make the test host-dependent. The stub is self-contained:
# getent is an OPTIONAL binary on the host, and the sandbox must answer
# the same way whether the host has one or not.
GETENT_STUB = """#!/usr/bin/env bash
if [ "${1:-}" = "passwd" ]; then
  shift
  if [ "${1:-}" = "--" ]; then shift; fi
  name="${1:-}"
  if [ -n "$name" ]; then
    while IFS=: read -r n u g h grp; do
      [ -n "$n" ] || continue
      if [ "$n" = "$name" ]; then
        printf '%s:x:%s:%s::%s:/bin/sh\\n' "$n" "$u" "$g" "$h"
        exit 0
      fi
    done < "$STUB_PASSWD_FILE"
  fi
fi
# The sandbox has no answer for anything else, and getent's status for
# "no such entry" is 2.
exit 2
"""


# An `id` stub: the sandbox's own identities, and nothing else.
#
# The script asks `id` four things: the uid of the user it runs as (to
# tell a root host from an ordinary one), the name of that user, and
# the uid and the gid of the user it wants to switch to. All of them
# decide which branch the script takes, and "whoever runs the test" is
# not an answer: on a host where the tests run as root it is a
# different answer than on a laptop. The stub is self-contained, so the
# answer is the same on every host.
ID_STUB = """#!/usr/bin/env bash
want=""
target=""
for arg in "$@"; do
  case "$arg" in
    -u) want="uid" ;;
    -un|-nu) want="name" ;;
    -g) want="gid" ;;
    -gn|-ng) want="group" ;;
    -*)
      printf "id: unrecognized option '%s'\\n" "$arg" >&2
      exit 1
      ;;
    *) target="$arg" ;;
  esac
done
entry=""
if [ -z "$target" ]; then
  entry="$STUB_INVOKING_USER $STUB_INVOKING_UID $STUB_INVOKING_GID $STUB_INVOKING_GROUP"
else
  while IFS=: read -r n u g h grp; do
    [ -n "$n" ] || continue
    [ "$n" = "$target" ] || continue
    entry="$n $u $g $grp"
    break
  done < "$STUB_PASSWD_FILE"
  if [ -z "$entry" ]; then
    # A name the sandbox does not hold is not a user, and `id` says so.
    printf "id: '%s': no such user\\n" "$target" >&2
    exit 1
  fi
fi
set -- $entry
case "$want" in
  name) printf '%s\\n' "$1" ;;
  uid) printf '%s\\n' "$2" ;;
  gid) printf '%s\\n' "$3" ;;
  group) printf '%s\\n' "$4" ;;
  *) printf 'uid=%s(%s) gid=%s(%s)\\n' "$2" "$1" "$3" "$4" ;;
esac
"""


def _passwd_file(env: dict[str, str]) -> Path:
    """The sandbox's passwd database: `name:uid:gid:home:group`, one per line."""
    return Path(env["STUB_PASSWD_FILE"])


def _register_user(
    env: dict[str, str],
    user: str,
    *,
    uid: str = USER_UID,
    gid: str = USER_UID,
    home: str | None = None,
    group: str | None = None,
) -> None:
    """Give the sandbox a passwd entry for `user`.

    The entry is what `getent` and `id` answer with, so it decides the
    home the provisioning hands the runner user and the uid the script
    reads to tell a root account from an ordinary one.
    """
    entry = f"{user}:{uid}:{gid}:{home or f'/home/{user}'}:{group or user}"
    with _passwd_file(env).open("a") as handle:
        handle.write(f"{entry}\n")


def _set_invoking_user(
    env: dict[str, str], user: str, *, uid: str, gid: str = USER_UID, group: str | None = None
) -> None:
    """Make the sandbox answer `id` with `user` as the user that runs the script."""
    env["STUB_INVOKING_USER"] = user
    env["STUB_INVOKING_UID"] = uid
    env["STUB_INVOKING_GID"] = gid
    env["STUB_INVOKING_GROUP"] = group or user


def _identity_stubs(env: dict[str, str]) -> None:
    """Put the sandbox's `id` and `getent` into the sandbox.

    Without them the script asks the HOST who it is running as, and the
    answer decides what it does: the uid tells it whether it is root,
    the name is the user it would switch to, and the passwd entry is
    the home it hands that user. "Whoever runs the test" is not an
    answer — the fleet's containerised runners run their jobs as root,
    and a fixture built out of that changes shape under the tests.
    """
    stub_dir = Path(env["STUB_DIR"])
    for name, body in (("id", ID_STUB), ("getent", GETENT_STUB)):
        path = stub_dir / name
        path.write_text(body)
        path.chmod(0o755)


def _sandbox(tmp_path: Path, arch: str = ARCH) -> dict[str, str]:
    """Environment that pins the install to the sandbox.

    `curl` is stubbed, `PROVISION_SUDO` is pinned to "env" so the install
    runs as the test user instead of asking for a password, and `HOME`
    points at an empty directory so the invoking user's home cannot
    decide what the script does. `RUNNER_HOMES` is pinned to a path that
    does not exist: the script's default names the live fleet
    (`/home/<runner-user>/actions-runner-linux*`), and a test that leaves
    the knob unset passes on a laptop — where those directories are
    absent — and fails on the runners, where they are not. The PATH holds
    only the binaries the script shells out to, so what the host happens
    to have installed cannot change what the script does.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    curl = stub_dir / "curl"
    curl.write_text(CURL_STUB)
    curl.chmod(0o755)

    api_json = tmp_path / "release.json"
    api_json.write_text(json.dumps(RELEASE_API))

    sysbin = _curated_bin(tmp_path)
    host_path = os.environ.get("PATH", "")

    tar = stub_dir / "tar"
    tar.write_text(TAR_STUB.format(real_tar=shutil.which("tar", path=host_path)))
    tar.chmod(0o755)
    install = stub_dir / "install"
    install.write_text(INSTALL_STUB.format(real_install=shutil.which("install", path=host_path)))
    install.chmod(0o755)
    chown = stub_dir / "chown"
    chown.write_text(CHOWN_STUB)
    chown.chmod(0o755)

    gh_dir = tmp_path / "usr-local-bin"
    real_stat = shutil.which("stat", path=host_path)
    assert real_stat is not None, "the sandbox needs stat and this host does not have it"
    stat_stub = stub_dir / "stat"
    stat_stub.write_text(SANDBOX_STAT_STUB.replace("{real_stat}", real_stat))
    stat_stub.chmod(0o755)

    tarball = _write_release_tarball(tmp_path, arch)
    digest = _sha256(tarball)
    checksums = tmp_path / "checksums.txt"
    checksums.write_text(f"{digest}  gh_{VERSION}_linux_{arch}.tar.gz\n")

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    passwd = tmp_path / "passwd"
    passwd.write_text("")

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{stub_dir}{os.pathsep}{sysbin}",
            "HOME": str(home),
            "PROVISION_SUDO": "env",
            "GH_INSTALL_PATH": str(tmp_path / "usr-local-bin" / "gh"),
            "RUNNER_HOMES": str(tmp_path / "no-such-runner-home"),
            # An unset parent list scans /home. On the fleet that finds the
            # live runners and the test stops measuring the sandbox.
            # Explicitly empty means scan nothing.
            "RUNNER_HOME_PARENTS": "",
            "STUB_API_JSON": str(api_json),
            "STUB_TARBALL": str(tarball),
            "STUB_CHECKSUMS": str(checksums),
            "STUB_PINNED_SHA256": digest,
            "STUB_CHECKSUMS_SHA256": _sha256(checksums),
            "STUB_BINARY_SHA256": hashlib.sha256(
                f"#!/bin/sh\necho 'gh version {VERSION} (2026-01-01)'\n".encode()
            ).hexdigest(),
            "STUB_CALL_LOG": str(tmp_path / "curl-calls.log"),
            "STUB_TAR_LOG": str(tmp_path / "tar-calls.log"),
            "STUB_INSTALL_LOG": str(tmp_path / "install-calls.log"),
            "STUB_CHOWN_LOG": str(tmp_path / "chown-calls.log"),
            "STUB_DIR": str(stub_dir),
            "STUB_PASSWD_FILE": str(passwd),
            "STUB_GH_DIR": str(gh_dir),
            "STUB_GH_DIR_REAL": str(gh_dir.resolve()),
            "STUB_GH_PATH": str(gh_dir / "gh"),
            "STUB_GH_PATH_REAL": str((gh_dir / "gh").resolve()),
        }
    )
    # The identities the sandbox answers with. The script runs as an
    # ORDINARY user here: the root flow is what `_root_host_with_runner_home`
    # sets up, and a sandbox that is root on one host and not on another
    # is a sandbox that tests something different on each of them.
    _identity_stubs(env)
    _set_invoking_user(env, INVOKING_USER, uid=USER_UID)
    _register_user(env, ROOT_USER, uid=ROOT_UID, gid=ROOT_UID, home="/root", group="root")
    _register_user(env, INVOKING_USER, uid=USER_UID, gid=USER_UID, home=str(home))
    # A runner home with no owner of its own belongs to the user that
    # runs the script — the "provision as the runner user" flow, where
    # the two are the same account.
    env["STUB_RUNNER_OWNER"] = INVOKING_USER
    _assert_sandbox_shape(
        env,
        stubbed=("curl", "tar", "install", "chown", "stat", "id", "getent"),
        absent=("node", "npm", "gh", "uv", "python3"),
    )
    return env


def _digest_overrides() -> str:
    """The recorded digests, replaced by the ones the sandbox serves.

    The sandbox serves its own tarball and its own checksum file, so
    the digests this repository records are replaced by the digests of
    those files. Everything else is the production path — the
    comparison, the failure and the order in which the check runs.
    """
    return (
        'gh_expected_sha256() { printf "%s" "$STUB_PINNED_SHA256"; }; '
        'gh_checksums_sha256() { printf "%s" "$STUB_CHECKSUMS_SHA256"; }; '
        'gh_binary_sha256() { printf "%s" "$STUB_BINARY_SHA256"; }; '
    )


def _install_script(env: dict[str, str], *, pin: bool = True, job_path: str | None = None) -> str:
    """The script that installs gh against the sandbox.

    With `pin=False` the production digest table is left alone: the
    release under test then is not in it, which is what the fail-closed
    behaviour is about.

    The default job PATH is the one the sandbox jobs get: the install
    path has to be on it, or the install refuses to write a gh that no
    job could find. With `job_path` the PATH of the job is a different
    one — the case of a host that points the install somewhere the
    jobs do not look.
    """
    override = _digest_overrides() if pin else ""
    path = _job_path(env) if job_path is None else job_path
    return (
        f'source "{SCRIPT}"; {override}uname_m=aarch64; DEFAULT_JOB_PATH="{path}"; ensure_gh_linux'
    )


def _run(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _trapped_install_script(env: dict[str, str]) -> str:
    """The install script, with a cleanup of the caller's own registered.

    `trap - EXIT` clears every EXIT trap, so a caller that registered a
    cleanup of its own would lose it — the install has to put the
    caller's trap back before it leaves.
    """
    return (
        'trap "echo caller-cleanup" EXIT; '
        f'source "{SCRIPT}"; '
        + _digest_overrides()
        + "uname_m=aarch64; "
        + f'DEFAULT_JOB_PATH="{_job_path(env)}"; '
        + "ensure_gh_linux"
    )


def _calls(env: dict[str, str]) -> list[str]:
    log = Path(env["STUB_CALL_LOG"])
    if not log.exists():
        return []
    return [line for line in log.read_text().splitlines() if line]


def _downloads(env: dict[str, str], asset: str = ASSET) -> list[str]:
    """The release downloads of one run — the asset itself."""
    return [c for c in _calls(env) if c.endswith(asset)]


# A `sudo` stub: it records the command it was asked to run and then runs
# it, dropping the flags sudo handles itself.
#
# The user sudo was asked to switch to is handed on in $STUB_SUDO_USER:
# the sandbox cannot change the user itself, so the identity the
# escalated command runs as has to be passed to it instead.
SUDO_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_SUDO_LOG"
sudo_user=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -E|-n|-H) shift ;;
    -u) sudo_user="$2"; shift 2 ;;
    --) shift; break ;;
    *) break ;;
  esac
done
export STUB_SUDO_USER="$sudo_user"
exec "$@"
"""


def _sudo_stub(env: dict[str, str]) -> None:
    """Put a recording `sudo` into the sandbox and point $PROVISION_SUDO at it.

    The sandbox pins $PROVISION_SUDO to "env" so the install runs as the
    test user; that pin cannot switch to another user, so a check that
    has to run AS the runner user needs a real escalation command here.
    """
    stub_dir = Path(env["STUB_DIR"])
    path = stub_dir / "sudo"
    path.write_text(SUDO_STUB)
    path.chmod(0o755)
    env["PROVISION_SUDO"] = "sudo"
    env["STUB_SUDO_LOG"] = str(stub_dir.parent / "sudo-calls.log")


def _privilege_stub(env: dict[str, str], name: str, body: str, log_name: str) -> None:
    """Put a privilege-dropping stub into the sandbox.

    `setpriv` and `runuser` are the ways root becomes another account
    without sudo. They are only in the sandbox when a test asks for
    them: a host that has them must not silently take a different path
    than a host that does not.
    """
    stub_dir = Path(env["STUB_DIR"])
    path = stub_dir / name
    path.write_text(body)
    path.chmod(0o755)
    env[f"STUB_{name.upper()}_LOG"] = str(stub_dir.parent / log_name)


# The proxy and CA settings the clean environment keeps: a download
# needs them, and none of them carries an identity.
PROXY_AND_CA_VARIABLES = (
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
)


# The ways root becomes another account without sudo, in the order the
# script tries them.
SWITCH_HELPERS = ("setpriv", "runuser", "su")


def _switch_helper(env: dict[str, str], name: str) -> None:
    """Put ONE of the no-sudo switch helpers into the sandbox."""
    body = {"setpriv": SETPRIV_STUB, "runuser": RUNUSER_STUB, "su": SU_STUB}[name]
    _privilege_stub(env, name, body, f"{name}-calls.log")


def _mv_stub(env: dict[str, str]) -> None:
    """Put an `mv` stub into the sandbox.

    The .path file of a runner home has to be replaced with a rename,
    and the call is what the test asserts on.
    """
    stub_dir = Path(env["STUB_DIR"])
    real_mv = shutil.which("mv", path=os.environ.get("PATH", ""))
    assert real_mv is not None, "the sandbox needs mv and this host does not have it"
    path = stub_dir / "mv"
    path.write_text(MV_STUB.format(real_mv=real_mv))
    path.chmod(0o755)
    env["STUB_MV_LOG"] = str(stub_dir.parent / "mv-calls.log")


def _brew_stub(env: dict[str, str]) -> None:
    """Put a `brew` stub into the sandbox."""
    stub_dir = Path(env["STUB_DIR"])
    path = stub_dir / "brew"
    path.write_text(BREW_STUB)
    path.chmod(0o755)
    env["STUB_BREW_LOG"] = str(stub_dir.parent / "brew-calls.log")


def _without_sudo(env: dict[str, str]) -> None:
    """Take sudo out of the sandbox.

    A root host does not always have sudo installed, and requiring it
    would fail a perfectly good host over a missing helper.
    """
    stub_dir = Path(env["STUB_DIR"])
    sudo = stub_dir / "sudo"
    if sudo.exists():
        sudo.unlink()
    env.pop("STUB_SUDO_LOG", None)


# An `id` stub that claims to be root. Only the bare `-u` is faked, so
# the script derives an empty escalation command; every other query is
# answered by the real id. The real id is looked up on the host instead
# of being hardcoded, so the stub works wherever the test runs.
#
# `id -u <user>` is NOT faked: the script asks it whether the runner
# user is root, and a stub that answered "0" for every user would make
# every runner home look root-owned.
# A `stat` stub that reports a DIFFERENT owner per runner home. Two
# runner homes on one host can belong to different users, and the check
# has to look at every one of them.
def _stat_stub_per_home() -> str:
    real_stat = shutil.which("stat", path=os.environ.get("PATH", ""))
    assert real_stat is not None, "the sandbox needs stat and this host does not have it"
    return f"""#!/usr/bin/env bash
for arg in "$@"; do
  case "$arg" in
    *runner-a*)
      printf '%s\\n' "$STUB_OWNER_A"
      exit 0
      ;;
    *runner-b*)
      printf '%s\\n' "$STUB_OWNER_B"
      exit 0
      ;;
  esac
done
exec "{real_stat}" "$@"
"""


# A `setpriv` stub: it records how the script asked to drop privileges
# and then runs the command it was handed, as the user it was told to
# become. The sandbox cannot change the user itself, so the identity the
# command runs as has to be passed to it instead.
# The sandbox cannot really change the user, so the stubs that stand in
# for the switch helpers pass the emulation knobs on: every STUB_*
# variable survives the clean `env -i` environment the script asks for.
# Nothing else does, so a variable the invoker leaked is still stripped.
KEEP_STUB_ENV = r"""
if [ "${args[0]:-}" = "--" ]; then
  args=("${args[@]:1}")
fi
stub_env=()
for name in "${!STUB_@}"; do
  stub_env+=("$name=${!name}")
done
if [ "${args[0]:-}" = "env" ] && [ "${args[1]:-}" = "-i" ]; then
  args=(env -i "${stub_env[@]}" "${args[@]:2}")
fi
"""

# What util-linux `runuser -u` and `su` (without -) do to the
# environment: HOME and SHELL are the target's, and so are USER and
# LOGNAME for a target that is not root. Everything else is kept.
#
# The target's home comes from the passwd entry, the way the real
# helpers get it: the tilde only knows the accounts the HOST knows, and
# the sandbox's runner user is synthetic.
TARGET_IDENTITY_ENV = r"""
target_home=""
entry="$(getent passwd -- "$user" 2>/dev/null)" || entry=""
case "$entry" in
  "$user":*)
    rest="${entry#"$user":}"
    for _ in 1 2 3 4; do rest="${rest#*:}"; done
    target_home="${rest%%:*}"
    ;;
esac
if [ -z "$target_home" ]; then
  case "$user" in
    "" | *[!A-Za-z0-9._-]*) ;;
    *) target_home="$(eval "printf '%s' ~$user")" ;;
  esac
fi
case "$target_home" in "~"*) target_home="" ;; esac
export HOME="$target_home" SHELL=/bin/sh
if [ "$user" != "root" ]; then
  export USER="$user" LOGNAME="$user"
fi
"""


SETPRIV_STUB = (
    r"""#!/usr/bin/env bash
printf 'setpriv %s\n' "$*" >> "$STUB_SETPRIV_LOG"
user=""
args=()
after=0
for arg in "$@"; do
  if [ "$after" = "1" ]; then
    args+=("$arg")
    continue
  fi
  case "$arg" in
    --reuid=*) user="${arg#--reuid=}" ;;
    --) after=1 ;;
  esac
done
export STUB_SUDO_USER="$user"
"""
    + KEEP_STUB_ENV
    + r"""
exec "${args[@]}"
"""
)


# A `setpriv` stub for a host where the switch itself does not work: the
# account cannot be changed at all. The script has to tell that apart
# from a command that ran and failed.
SETPRIV_STUB_THAT_CANNOT_SWITCH = """#!/usr/bin/env bash
printf 'setpriv %s\\n' "$*" >> "$STUB_SETPRIV_LOG"
printf 'setpriv: failed to set uid\\n' >&2
exit 1
"""


# An `mv` stub: it records the call and then does it. The .path file of
# a runner home has to be REPLACED with a rename, and the call itself is
# what the test asserts on.
MV_STUB = """#!/usr/bin/env bash
printf 'mv %s\\n' "$*" >> "$STUB_MV_LOG"
exec "{real_mv}" "$@"
"""


# A `brew` stub: it records the call. Homebrew refuses to run as root,
# so the provisioning has to install as the tool user.
BREW_STUB = """#!/usr/bin/env bash
printf 'brew %s\\n' "$*" >> "$STUB_BREW_LOG"
exit 0
"""


# A `runuser` stub, the second way root drops to another account
# without sudo. It models what `runuser -u` really does to the
# environment: see TARGET_IDENTITY_ENV.
RUNUSER_STUB = (
    r"""#!/usr/bin/env bash
printf 'runuser %s\n' "$*" >> "$STUB_RUNUSER_LOG"
user=""
args=()
after=0
for arg in "$@"; do
  if [ "$after" = "1" ]; then
    args+=("$arg")
    continue
  fi
  case "$arg" in
    -u) after=2 ;;
    --) after=1 ;;
    *)
      if [ "$after" = "2" ]; then
        user="$arg"
        after=1
      fi
      ;;
  esac
done
export STUB_SUDO_USER="$user"
"""
    + TARGET_IDENTITY_ENV
    + KEEP_STUB_ENV
    + r"""
exec "${args[@]}"
"""
)


# A `su` stub, the last way root drops to another account without sudo.
# `su -s <shell> -c <command> <user>` takes the command as ONE string;
# the stub models the environment `su` (without -) really presents (see
# TARGET_IDENTITY_ENV) and passes the STUB_* knobs into the clean
# environment the command string asks for.
SU_STUB = (
    r"""#!/usr/bin/env bash
printf 'su %s\n' "$*" >> "$STUB_SU_LOG"
shell=/bin/sh
cmd=""
user=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -s) shell="$2"; shift 2 ;;
    -c) cmd="$2"; shift 2 ;;
    *) user="$1"; shift ;;
  esac
done
export STUB_SUDO_USER="$user"
"""
    + TARGET_IDENTITY_ENV
    + r"""
prefix="exec 'env' '-i' "
if [ "${cmd#"$prefix"}" != "$cmd" ]; then
  quoted=""
  for name in "${!STUB_@}"; do
    kv="$name=${!name}"
    quoted="$quoted'${kv//\'/\'\\\'\'}' "
  done
  cmd="$prefix$quoted${cmd#"$prefix"}"
fi
exec "$shell" -c "$cmd"
"""
)

# `apt-get` and `npm` stubs: the provisioning only has to get past them.
NOOP_STUB = """#!/usr/bin/env bash
exit 0
"""

# A `curl` stub for the pinned Node install: nodejs.org archives are
# served from a fixture the test builds, and every other URL fails so a
# wandering install cannot reach the network.
CURL_NODE_STUB = """#!/usr/bin/env bash
set -euo pipefail
url=""
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
printf '%s\\n' "$url" >> "${STUB_NODE_CURL_LOG:-/dev/null}"
case "$url" in
  *nodejs.org/dist/*)
    cat "$STUB_NODE_TAR" > "$out"
    ;;
  *)
    printf 'unexpected url: %s\\n' "$url" >&2
    exit 22
    ;;
esac
"""


# A pinned Node 26.15.1 archive fixture: the layout of the official
# node-v<version>-linux-x64.tar.xz release with a node that reports the
# pinned version.
def _make_node_fixture(tmp_path: Path, version: str = "26.15.1") -> tuple[Path, str]:
    node_body = f"#!/bin/sh\nprintf 'v{version}\\n'\n".encode()
    npm_body = b"#!/usr/bin/env node\nconsole.log('npm');\n"
    tar_path = tmp_path / f"node-v{version}-linux-x64.tar.xz"
    root = f"node-v{version}-linux-x64"
    with tarfile.open(tar_path, "w:xz") as tf:
        for name, data, mode in (
            (f"{root}/bin/node", node_body, 0o755),
            (f"{root}/bin/npm", npm_body, 0o755),
            (f"{root}/lib/node_modules/npm/bin/npm-cli.js", npm_body, 0o755),
            (f"{root}/include/node/node.h", b"/* headers */\n", 0o644),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))
    return tar_path, hashlib.sha256(tar_path.read_bytes()).hexdigest()


def _node_sandbox(tmp_path: Path, *, as_root: bool, with_sudo: bool) -> dict[str, str]:
    """Environment for driving `ensure_node_linux` without touching the host.

    When `as_root` is true, `ID_STUB` and `GETENT_STUB` are configured
    via `_set_invoking_user` and `_register_user` to report `root` (uid 0)
    so the script derives an empty escalation command — the way
    `gh-runners provision` is normally run; otherwise they report the
    synthetic `INVOKING_USER`. `with_sudo` installs a `sudo` stub that
    records what it was asked to run.
    `RUNNER_HOMES` is pinned to a path that does not exist, for the same
    reason `_sandbox` pins it: the script default names the live fleet,
    and a test that leaves it unset answers differently on the runners
    than it does on a laptop.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)

    def _stub(name: str, body: str) -> None:
        path = stub_dir / name
        path.write_text(body)
        path.chmod(0o755)

    node_tar, node_sha = _make_node_fixture(tmp_path)
    node_root = tmp_path / "usr-local-node"
    node_root.mkdir(exist_ok=True, mode=0o755)

    _stub("curl", CURL_NODE_STUB)
    _stub("apt-get", NOOP_STUB)
    _stub("npm", NOOP_STUB)
    _stub("chown", CHOWN_STUB)
    if with_sudo:
        _stub("sudo", SUDO_STUB)
    real_stat = shutil.which("stat", path=os.environ.get("PATH", ""))
    assert real_stat is not None, "the sandbox needs stat and this host does not have it"
    _stub("stat", SANDBOX_STAT_STUB.replace("{real_stat}", real_stat))

    sysbin = _curated_bin(tmp_path)

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    passwd = tmp_path / "passwd"
    passwd.write_text("")

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{stub_dir}{os.pathsep}{sysbin}",
            "HOME": str(home),
            "NPM_PREFIX": str(tmp_path / "npm-prefix"),
            "NODE_INSTALL_ROOT": str(node_root),
            "DEFAULT_JOB_PATH": f"{node_root}/bin:{sysbin}",
            "STUB_NODE_TAR": str(node_tar),
            "STUB_NODE_TAR_SHA256": node_sha,
            "STUB_NODE_CURL_LOG": str(tmp_path / "node-curl.log"),
            "STUB_NODE_ROOT_DIR": str(node_root),
            "STUB_NODE_ROOT_DIR_REAL": str(node_root.resolve()),
            "RUNNER_HOMES": str(tmp_path / "no-such-runner-home"),
            "RUNNER_HOME_PARENTS": "",
            "STUB_SUDO_LOG": str(tmp_path / "sudo-calls.log"),
            "STUB_CHOWN_LOG": str(tmp_path / "chown-calls.log"),
            "STUB_DIR": str(stub_dir),
            "STUB_PASSWD_FILE": str(passwd),
        }
    )
    env.pop("PROVISION_SUDO", None)
    # The identity the script runs as decides what it does: a root host
    # needs no escalation at all, and an ordinary one does. The sandbox
    # answers with a synthetic user, so the two flows are the same on a
    # laptop and on a runner whose jobs run as root.
    _identity_stubs(env)
    if as_root:
        _set_invoking_user(env, ROOT_USER, uid=ROOT_UID, gid=ROOT_UID, group="root")
        _register_user(env, ROOT_USER, uid=ROOT_UID, gid=ROOT_UID, home="/root", group="root")
        env["STUB_RUNNER_OWNER"] = ROOT_USER
    else:
        _set_invoking_user(env, INVOKING_USER, uid=USER_UID)
        _register_user(env, INVOKING_USER, uid=USER_UID, gid=USER_UID, home=str(home))
        env["STUB_RUNNER_OWNER"] = INVOKING_USER
    _assert_sandbox_shape(
        env,
        stubbed=("curl", "apt-get", "npm", "chown", "stat", "id", "getent"),
        absent=("node", "gh", "uv", "python3"),
    )
    return env


def _fake_gh(path: Path, version: str) -> None:
    """Put a gh at the install path, the way a hand-provisioned host has."""
    created = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if created:
        # The dir the provisioning creates is 0755. The umask of the
        # test host (002) would otherwise hand out 0775, and a group
        # writable dir is one the provisioning refuses — so the test
        # would be measuring the umask instead of the install.
        path.parent.chmod(0o755)
    path.write_text(f"#!/bin/sh\necho 'gh version {version} (2026-01-01)'\n")
    path.chmod(0o755)


def _gh_dir(env: dict[str, str], *, mode: int = 0o755) -> Path:
    """The dir that holds the gh, with the mode a real host has.

    The provisioning creates that dir 0755 and refuses a dir that is
    group or other writable, so a test that wants the install to
    succeed has to hand it a dir the host would have.
    """
    directory = Path(env["GH_INSTALL_PATH"]).parent
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(mode)
    return directory


# A `gh` that emulates the mode bits of the binary it stands in for.
#
# The sandbox cannot change the user a command runs as, so the stub
# emulates what the kernel does with the mode bits: root runs
# everything, every other user needs an execute bit that applies to
# them. $STUB_SUDO_USER is the user the escalated command runs as.
#
# The interpreter is spelled out: the check runs the binary under the
# default job PATH, and that PATH does not carry the sandbox's bash.
GH_STUB = """#!{bash}
who="${{STUB_SUDO_USER:-${{STUB_INVOKING_USER:-}}}}"
if [ -z "$who" ]; then
  printf '%s: sandbox identity not set\\n' "$0" >&2
  exit 2
fi
if [ -n "${{STUB_GH_IDENTITY_FILE:-}}" ]; then
  printf '%s\\n' "$who" > "$STUB_GH_IDENTITY_FILE"
fi
if [ -n "${{STUB_GH_HOME_FILE:-}}" ]; then
  printf '%s\\n' "${{HOME:-}}" > "$STUB_GH_HOME_FILE"
fi
if [ -n "${{STUB_GH_ENV_FILE:-}}" ]; then
  for name in HOME USER LOGNAME XDG_CONFIG_HOME GH_CONFIG_DIR \\
    http_proxy https_proxy no_proxy all_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY \\
    SSL_CERT_FILE SSL_CERT_DIR CURL_CA_BUNDLE REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS; do
    if [ -n "${{!name+x}}" ]; then
      printf '%s=%s\\n' "$name" "${{!name}}"
    fi
  done > "$STUB_GH_ENV_FILE"
  printf 'PWD=%s\\n' "$PWD" >> "$STUB_GH_ENV_FILE"
fi
if [ "$who" != "root" ]; then
  mode="$(stat -c '%a' "$0" 2>/dev/null || stat -f '%Lp' "$0" 2>/dev/null || echo 755)"
  owner="$(stat -c '%U' "$0" 2>/dev/null || stat -f '%Su' "$0" 2>/dev/null || echo "$who")"
  bits="${{mode: -3}}"
  odd() {{ case "$1" in 1|3|5|7) return 0 ;; *) return 1 ;; esac; }}
  allowed=0
  if [ "$owner" = "$who" ]; then
    odd "${{bits:0:1}}" && allowed=1
  else
    odd "${{bits:1:1}}" && allowed=1
    odd "${{bits:2:1}}" && allowed=1
  fi
  if [ "$allowed" -ne 1 ]; then
    printf '%s: Permission denied\\n' "$0" >&2
    exit 126
  fi
fi
echo 'gh version 2.103.3 (2026-01-01)'
"""


def _gh_stub(env: dict[str, str], *, mode: int = 0o755) -> Path:
    """Put a gh at the install path that honours the mode bits."""
    bash = shutil.which("bash", path=os.environ.get("PATH", ""))
    assert bash is not None, "the sandbox needs bash and this host does not have it"
    path = Path(env["GH_INSTALL_PATH"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(GH_STUB.format(bash=bash))
    path.chmod(mode)
    return path


def _job_path(env: dict[str, str]) -> str:
    """The PATH a GitHub Actions job gets, with the install dir on it.

    The default job PATH of the script, with the sandbox install
    directory in front of it — the same shape a job sees on the host.
    """
    return (
        f"{Path(env['GH_INSTALL_PATH']).parent}"
        ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    )


def _verify_script(env: dict[str, str], *, job_path: str | None = None) -> str:
    """The script that runs the runner-user check against the sandbox."""
    path = _job_path(env) if job_path is None else job_path
    return f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{path}"; verify_gh_runnable'


def _root_host_with_runner_home(
    tmp_path: Path, env: dict[str, str], owner: str, *, resolvable: bool = True
) -> Path:
    """Make the sandbox look like a root host that has a runner home.

    `id` reports root — provisioning runs as root — and `stat` reports
    the runner user as the owner of the runner home. The runner home
    itself is a plain directory: what matters is who owns it.

    The runner home is NOT under $HOME: root's home holds no runner
    directory, so a $HOME-based lookup finds nothing and falls back to
    root — which is exactly the case the check has to get right. The
    runner home is named through the RUNNER_HOMES knob instead, with the
    absolute path the fleet really uses.

    The owner is a SYNTHETIC identity: it is registered in the sandbox's
    own passwd database, so the home the provisioning hands it is the
    same on every host. `resolvable=False` leaves the name out of the
    database — that is what a user the passwd database does not hold
    looks like, and the script has to cope with one.
    """
    _set_invoking_user(env, ROOT_USER, uid=ROOT_UID, gid=ROOT_UID, group="root")
    env["STUB_RUNNER_OWNER"] = owner
    if resolvable:
        _register_runner_user(tmp_path, env, owner)

    runner_home = tmp_path / "runner-homes" / "actions-runner-linux"
    runner_home.mkdir(parents=True)
    env["RUNNER_HOMES"] = str(runner_home)
    return runner_home


def _register_runner_user(tmp_path: Path, env: dict[str, str], user: str) -> Path:
    """Give the sandbox a passwd entry for a runner user, with a home.

    The home is a directory of the sandbox and it exists: the command
    the script switches to starts IN the target's home, and a home that
    is not there is a command that starts in / instead.
    """
    home = tmp_path / "homes" / user
    home.mkdir(parents=True, exist_ok=True)
    _register_user(env, user, uid=USER_UID, gid=USER_UID, home=str(home))
    return home


def _two_runner_homes(
    tmp_path: Path, env: dict[str, str], owner_a: str, owner_b: str
) -> tuple[Path, Path]:
    """A host with two runner homes that belong to DIFFERENT users."""
    stub_dir = Path(env["STUB_DIR"])
    stat = stub_dir / "stat"
    stat.write_text(_stat_stub_per_home())
    stat.chmod(0o755)
    _set_invoking_user(env, ROOT_USER, uid=ROOT_UID, gid=ROOT_UID, group="root")
    env["STUB_OWNER_A"] = owner_a
    env["STUB_OWNER_B"] = owner_b
    _register_runner_user(tmp_path, env, owner_a)
    _register_runner_user(tmp_path, env, owner_b)

    home_a = tmp_path / "runner-homes" / "runner-a"
    home_b = tmp_path / "runner-homes" / "runner-b"
    home_a.mkdir(parents=True)
    home_b.mkdir(parents=True)
    env["RUNNER_HOMES"] = f"{home_a} {home_b}"
    return home_a, home_b


class TestScript:
    def test_script_parses(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(SCRIPT)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr

    def test_install_target_is_on_the_default_job_path(self, tmp_path: Path) -> None:
        """gh has to resolve from the PATH a GitHub Actions job gets."""
        env = _sandbox(tmp_path)
        # The defaults, not the sandbox overrides.
        del env["GH_INSTALL_PATH"]
        script = f'source "{SCRIPT}"; printf "%s\\n" "$GH_INSTALL_PATH" "$DEFAULT_JOB_PATH"'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        install_path, job_path = result.stdout.split("\n")[:2]
        assert install_path == "/usr/local/bin/gh"
        assert "/usr/local/bin" in job_path.split(":")


class TestArchitecture:
    """The wrong asset name is a 404, so the mapping has to be exact."""

    def _arch(self, tmp_path: Path, machine: str) -> str:
        script = f'source "{SCRIPT}"; uname_m={machine}; gh_linux_arch'
        result = _run(script, _sandbox(tmp_path))
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def test_aarch64_maps_to_arm64(self, tmp_path: Path) -> None:
        assert self._arch(tmp_path, "aarch64") == "arm64"

    def test_x86_64_maps_to_amd64(self, tmp_path: Path) -> None:
        assert self._arch(tmp_path, "x86_64") == "amd64"

    def test_unsupported_architecture_fails(self, tmp_path: Path) -> None:
        """The diagnostic has to reach the operator, not the captured value.

        The caller captures stdout in a command substitution, so a message
        on stdout would be swallowed into the captured value and the
        operator would see a bare exit code with no explanation.
        """
        script = f'source "{SCRIPT}"; uname_m=sparc64; gh_linux_arch'
        result = _run(script, _sandbox(tmp_path))
        assert result.returncode != 0
        assert "unsupported architecture" in result.stderr

    def test_the_production_path_reports_the_unsupported_architecture(self, tmp_path: Path) -> None:
        """The install itself has to say WHY it gave up."""
        env = _sandbox(tmp_path)
        script = (
            f'source "{SCRIPT}"; uname_m=sparc64; DEFAULT_JOB_PATH="{_job_path(env)}"; '
            "ensure_gh_linux"
        )
        result = _run(script, env)
        assert result.returncode != 0, "an unsupported architecture must fail the install"
        assert "unsupported architecture" in result.stderr, (
            f"the reason has to reach stderr, got: {result.stderr}"
        )
        assert "no GitHub CLI asset for this architecture" in result.stdout
        assert not Path(env["GH_INSTALL_PATH"]).exists(), "nothing must be installed"


class TestVersion:
    """The release is pinned: a moving target is not an install."""

    def test_the_default_version_is_pinned(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; printf "%s\\n" "$GH_VERSION"; gh_version'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        pinned, resolved = result.stdout.split("\n")[:2]
        assert pinned == PINNED_VERSION
        assert resolved == VERSION

    def test_the_pinned_release_is_not_looked_up(self, tmp_path: Path) -> None:
        """A pinned release must not depend on the release API."""
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; gh_version'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "api.github.com" not in "\n".join(_calls(env))

    def test_the_release_api_is_never_consulted(self, tmp_path: Path) -> None:
        """The install does not ask the GitHub API which release is newest.

        A release that is looked up at install time has no recorded
        digest, and the upstream checksum file is not an alternative:
        it arrives from the same origin as the tarball.
        """
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; gh_version'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "api.github.com" not in "\n".join(_calls(env))

    def test_a_latest_request_is_refused(self, tmp_path: Path) -> None:
        """GH_VERSION=latest has no recorded digest, so it is not installed."""
        env = _sandbox(tmp_path)
        env["GH_VERSION"] = "latest"
        script = f'source "{SCRIPT}"; gh_version'
        result = _run(script, env)
        assert result.returncode != 0, "a release that is named at install time is refused"
        assert "GH_VERSION=latest is not supported" in result.stderr
        assert "no recorded sha256" in result.stderr

    def test_pinned_version_wins(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        env["GH_VERSION"] = "v2.100.0"
        script = f'source "{SCRIPT}"; gh_version'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "2.100.0"


class TestPinnedDigest:
    """The digest has to be recorded here, not fetched with the asset."""

    def test_the_pinned_release_has_a_recorded_digest(self, tmp_path: Path) -> None:
        """The recorded digests are the ones upstream publishes.

        Both of them are checked by value: a format check would pass for
        any 64 hex characters, so a typo or a swapped constant would
        reach the fleet unnoticed.
        """
        env = _sandbox(tmp_path)
        script = (
            f'source "{SCRIPT}"; gh_expected_sha256 2.103.3 arm64; '
            'printf "\\n"; gh_expected_sha256 2.103.3 amd64'
        )
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        arm64, amd64 = result.stdout.split("\n")[:2]
        assert arm64 == PINNED_ARM64_SHA256
        assert amd64 == PINNED_AMD64_SHA256

    def test_the_pinned_binary_has_a_recorded_digest(self, tmp_path: Path) -> None:
        """The on-disk file is pinned by its own digest, not the tarball's."""
        env = _sandbox(tmp_path)
        script = (
            f'source "{SCRIPT}"; gh_binary_sha256 2.103.3 arm64; '
            'printf "\\n"; gh_binary_sha256 2.103.3 amd64'
        )
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        arm64, amd64 = result.stdout.split("\n")[:2]
        assert arm64 == PINNED_ARM64_BINARY_SHA256
        assert amd64 == PINNED_AMD64_BINARY_SHA256

    def test_an_unpinned_release_has_no_recorded_digest(self, tmp_path: Path) -> None:
        """An unknown release must not be installed on trust."""
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; gh_expected_sha256 9.9.9 arm64 && echo found || echo missing'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "missing" in result.stdout

    def test_the_verification_without_the_requested_release_fails_closed(
        self, tmp_path: Path
    ) -> None:
        """A release that is not recorded has no anchor, and the check fails.

        The upstream checksum file may not stand in for a missing
        recorded digest either: it arrives from the same origin as the
        tarball. The check therefore fails with the message that says
        what is wrong instead of installing the asset on trust.
        """
        env = _sandbox(tmp_path)
        verify_dir = tmp_path / "verify"
        verify_dir.mkdir()
        script = (
            f'source "{SCRIPT}"; '
            f'verify_gh_asset "{verify_dir}" "$STUB_TARBALL" 9.9.9 arm64 "{ASSET}"'
        )

        result = _run(script, env)

        assert result.returncode == 1, result.stderr
        assert "unbound variable" not in result.stderr, result.stderr
        assert "no pinned sha256 for the GitHub CLI 9.9.9 arm64 asset" in result.stdout

    def test_the_upstream_checksum_file_is_fetched_as_corroboration(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _run(_install_script(env), env)
        checksums = (
            f"https://github.com/cli/cli/releases/download/v{VERSION}/gh_{VERSION}_checksums.txt"
        )
        assert checksums in _calls(env)


class TestUnpinnedRelease:
    """A release without a recorded digest has to fail closed.

    The upstream checksum file arrives from the same origin as the
    tarball, so it catches a broken download but not a compromised
    release. Every release the install accepts has its digest recorded
    in the script — a "latest" request names no release in advance, so
    it has none, and it is refused.
    """

    def test_a_pinned_release_without_a_recorded_digest_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _serve_release(env, tmp_path, "9.9.9")
        env["GH_VERSION"] = "v9.9.9"

        result = _run(_install_script(env, pin=False), env)

        assert result.returncode != 0, "a release without a recorded digest must not install"
        assert "no pinned sha256 for the GitHub CLI 9.9.9 arm64 asset" in result.stdout
        assert "add the digest to gh_expected_sha256 for 9.9.9 arm64" in result.stdout
        assert _downloads(env) == [], "nothing may be downloaded"
        assert not Path(env["STUB_TAR_LOG"]).exists(), "the archive must not be unpacked"
        assert not Path(env["STUB_INSTALL_LOG"]).exists(), "nothing must be installed"
        assert not Path(env["GH_INSTALL_PATH"]).exists(), "nothing must be installed"

    def test_the_upstream_checksum_file_does_not_replace_the_recorded_digest(
        self, tmp_path: Path
    ) -> None:
        """The upstream file corroborates a recorded digest, it never replaces one."""
        env = _sandbox(tmp_path)
        # The upstream file describes the tarball perfectly. It still
        # must not be the anchor for a pinned release.
        _serve_release(env, tmp_path, "9.9.9")
        env["GH_VERSION"] = "v9.9.9"

        result = _run(_install_script(env, pin=False), env)

        assert result.returncode != 0
        assert "not pinned; the digest comes from the upstream" not in result.stdout

    def test_a_latest_request_is_refused_and_nothing_is_downloaded(self, tmp_path: Path) -> None:
        """A release that is named at install time has no recorded digest.

        The upstream checksum file describes the tarball perfectly, and
        it still may not stand in for a recorded digest: it arrives from
        the same origin as the tarball, so it cannot vouch for it.
        """
        env = _sandbox(tmp_path)
        _serve_release(env, tmp_path, "9.9.9")
        api = tmp_path / "release-9.json"
        api.write_text(json.dumps({"tag_name": "v9.9.9", "assets": []}))
        env["STUB_API_JSON"] = str(api)
        env["GH_VERSION"] = "latest"

        result = _run(_install_script(env, pin=False), env)

        assert result.returncode != 0, "a release without a recorded digest is not installed"
        assert "GH_VERSION=latest is not supported" in result.stderr
        assert "not pinned; the digest comes from the upstream" not in result.stdout
        assert _downloads(env) == [], "nothing may be downloaded"
        assert not Path(env["GH_INSTALL_PATH"]).exists(), "nothing must be installed"

    def test_a_pinned_release_with_a_recorded_digest_is_installed(self, tmp_path: Path) -> None:
        """The fail-closed rule must not stop the release that is recorded."""
        env = _sandbox(tmp_path)
        env["GH_VERSION"] = PINNED_VERSION

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stderr
        assert Path(env["GH_INSTALL_PATH"]).exists()


class TestInstall:
    def test_install_places_an_executable_gh_at_the_install_path(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stderr
        assert install_path.exists(), "gh was not installed"
        assert stat.S_IMODE(install_path.stat().st_mode) == 0o755
        assert os.access(install_path, os.X_OK)
        assert (
            f"gh version {VERSION}"
            in subprocess.run(
                [str(install_path), "--version"], capture_output=True, text=True, check=True
            ).stdout
        )

    def test_install_downloads_the_asset_for_the_host_architecture(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)

        _run(_install_script(env), env)

        assert f"https://github.com/cli/cli/releases/download/v{VERSION}/{ASSET}" in _calls(env)

    def test_install_is_idempotent(self, tmp_path: Path) -> None:
        """A second run must not fail and must not download anything again."""
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])

        first = _run(_install_script(env), env)
        assert first.returncode == 0, first.stderr

        second = _run(_install_script(env), env)

        assert second.returncode == 0, second.stderr
        assert "already present" in second.stdout
        assert _downloads(env) == [
            f"https://github.com/cli/cli/releases/download/v{VERSION}/{ASSET}"
        ], "a second run must not download again"
        assert install_path.exists()

    def test_a_tampered_asset_is_not_installed(self, tmp_path: Path) -> None:
        """A digest that does not match has to stop the install.

        The check runs before the archive is unpacked and before anything
        is written to the install path: a tampered tarball must never
        reach /usr/local/bin, and the binary that is already there must
        be left alone.
        """
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        _fake_gh(install_path, "2.100.0")
        env["STUB_PINNED_SHA256"] = "0" * 64

        result = _run(_install_script(env), env)

        assert result.returncode != 0, "a tampered asset must fail the install"
        assert "sha256 mismatch" in result.stdout
        assert "refusing to install an unverified GitHub CLI" in result.stdout
        assert not Path(env["STUB_TAR_LOG"]).exists(), "the archive must not be unpacked"
        assert not Path(env["STUB_INSTALL_LOG"]).exists(), "nothing must be installed"
        installed = subprocess.run(
            [str(install_path), "--version"], capture_output=True, text=True, check=True
        ).stdout
        assert "gh version 2.100.0" in installed, "the old gh must be untouched"

    def test_a_tampered_asset_leaves_the_target_path_untouched(self, tmp_path: Path) -> None:
        """The install path must not even be created for a bad download."""
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        env["STUB_PINNED_SHA256"] = "0" * 64

        result = _run(_install_script(env), env)

        assert result.returncode != 0
        assert not install_path.exists(), "the install path must be left untouched"
        assert not install_path.parent.exists(), "the install directory must not be created"

    def test_an_upstream_checksum_that_disagrees_is_fatal(self, tmp_path: Path) -> None:
        """The checksum file corroborates the recorded digest — it cannot
        replace it, and a file that disagrees is a red flag."""
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        Path(env["STUB_CHECKSUMS"]).write_text(f"{'1' * 64}  {ASSET}\n")
        # The sandbox serves the tampered file and the script trusts
        # exactly the file it was handed.
        env["STUB_CHECKSUMS_SHA256"] = _sha256(Path(env["STUB_CHECKSUMS"]))

        result = _run(_install_script(env), env)

        assert result.returncode != 0
        assert "upstream checksum file disagrees" in result.stdout
        assert not install_path.exists()

    def test_a_checksum_file_that_is_not_the_recorded_one_does_not_block(
        self, tmp_path: Path
    ) -> None:
        """A re-published checksum file must not block a valid pinned install.

        The recorded digest is the anchor and it already decided; a
        checksum file that is not the one this repository recorded is
        simply not used to corroborate anything.
        """
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        Path(env["STUB_CHECKSUMS"]).write_text(f"{'1' * 64}  {ASSET}\n")

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stderr
        assert "is not the one this repository recorded" in result.stderr
        assert install_path.exists(), "the recorded digest decides, and it matched"

    def test_the_install_does_not_swallow_the_callers_cleanup(self, tmp_path: Path) -> None:
        """Only the trap the install installed may be removed again.

        `trap - EXIT` clears every EXIT trap, so a caller that registered
        a cleanup of its own would lose it.
        """
        env = _sandbox(tmp_path)
        script = _trapped_install_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        assert "caller-cleanup" in result.stdout, "the caller's EXIT trap was swallowed"

    def test_a_failed_install_keeps_the_callers_cleanup(self, tmp_path: Path) -> None:
        """The caller's cleanup has to run when the install fails too.

        The trap the install installs replaces the caller's own, and the
        failure path leaves the script through `exit` — so the caller's
        trap has to be put back before that exit, not from inside the
        EXIT handler (a trap registered there is never run).
        """
        env = _sandbox(tmp_path)
        env["STUB_PINNED_SHA256"] = "0" * 64
        script = _trapped_install_script(env)

        result = _run(script, env)

        assert result.returncode != 0, "the tampered asset has to fail the install"
        assert "caller-cleanup" in result.stdout, "the caller's EXIT trap was swallowed"

    def test_a_failed_download_keeps_the_callers_cleanup(self, tmp_path: Path) -> None:
        """A download that dies must still run the caller's cleanup.

        The trap the install installs replaces the caller's own, and the
        failure path leaves the script through `exit` — so the caller's
        trap has to be put back before that exit, not from inside the
        EXIT handler (a trap registered there is never run).

        The download is the failure that matters: a network error, a 404
        or a TLS error is the most likely one, and it used to abort the
        script with `set -e` while the install's own trap was still
        installed — the caller's cleanup was lost with it.
        """
        env = _sandbox(tmp_path)
        env["STUB_DOWNLOAD_FAILS"] = "1"
        script = _trapped_install_script(env)

        result = _run(script, env)

        assert result.returncode != 0, "a failed download has to fail the install"
        assert "caller-cleanup" in result.stdout, "the caller's EXIT trap was swallowed"
        assert not Path(env["GH_INSTALL_PATH"]).exists(), "nothing must be installed"

    def test_a_failed_unpack_keeps_the_callers_cleanup(self, tmp_path: Path) -> None:
        """The same has to hold for a failure after the download.

        The archive is broken, but its digest is the recorded one: the
        install gets past the checksum check and dies on the unpack.
        """
        env = _sandbox(tmp_path)
        broken = tmp_path / "not-a-tarball"
        broken.write_bytes(b"this is not a gzip stream")
        digest = _sha256(broken)
        env["STUB_TARBALL"] = str(broken)
        env["STUB_PINNED_SHA256"] = digest
        checksums = tmp_path / "checksums-broken.txt"
        checksums.write_text(f"{digest}  {ASSET}\n")
        env["STUB_CHECKSUMS"] = str(checksums)
        script = _trapped_install_script(env)

        result = _run(script, env)

        assert result.returncode != 0, "a broken archive has to fail the install"
        assert "caller-cleanup" in result.stdout, "the caller's EXIT trap was swallowed"
        assert not Path(env["GH_INSTALL_PATH"]).exists(), "nothing must be installed"

    def test_an_install_path_off_the_job_path_fails_before_the_download(
        self, tmp_path: Path
    ) -> None:
        """A gh the jobs cannot find is not worth downloading.

        The install honours $GH_INSTALL_PATH, so a path that is not on
        the default job PATH produces a host that looks provisioned and
        still dies with "gh: command not found" in every job. The check
        runs BEFORE the download: a host that is pointed at the wrong
        place fails immediately instead of after a release has been
        fetched, unpacked and written — and then thrown away.
        """
        env = _sandbox(tmp_path)

        result = _run(_install_script(env, job_path="/usr/bin"), env)

        assert result.returncode != 0, "a gh off the job PATH must fail the install"
        assert "is not on the default job PATH" in result.stdout
        assert "gh: command not found" in result.stdout
        assert _downloads(env) == [], "nothing may be downloaded"
        assert not Path(env["STUB_TAR_LOG"]).exists(), "the archive must not be unpacked"
        assert not Path(env["STUB_INSTALL_LOG"]).exists(), "nothing must be installed"
        assert not Path(env["GH_INSTALL_PATH"]).exists(), "nothing must be installed"


class TestArchgateTrap:
    """The archgate install must not swallow the caller's cleanup either.

    `trap - EXIT` clears EVERY EXIT trap, and the archgate install runs
    AFTER the gh install — so an unconditional `trap - EXIT` there takes
    the cleanup the caller registered away again, exactly like the gh
    install used to.
    """

    def test_the_archgate_install_keeps_the_callers_cleanup(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        env["ARCHGATE_INSTALL_PATH"] = str(Path(env["STUB_GH_DIR"]) / "archgate")
        archgate_body = b"#!/bin/sh\necho 'archgate 0.63.0 (superman-reviewed)'\n"
        archgate_tar = tmp_path / "archgate-fixture.tar.gz"
        with tarfile.open(archgate_tar, "w:gz") as tf:
            info = tarfile.TarInfo("archgate")
            info.size = len(archgate_body)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(archgate_body))
        env["STUB_ARCHGATE_TAR"] = str(archgate_tar)
        env["STUB_ARCHGATE_TAR_SHA256"] = hashlib.sha256(archgate_tar.read_bytes()).hexdigest()
        env["STUB_ARCHGATE_BIN_SHA256"] = hashlib.sha256(archgate_body).hexdigest()
        script = (
            'trap "echo caller-cleanup" EXIT; '
            f'source "{SCRIPT}"; '
            'archgate_expected_sha256() { printf "%s" "$STUB_ARCHGATE_TAR_SHA256"; }; '
            'archgate_binary_sha256() { printf "%s" "$STUB_ARCHGATE_BIN_SHA256"; }; '
            "uname_s=Linux; uname_m=aarch64; "
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; '
            "ensure_archgate"
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        assert "caller-cleanup" in result.stdout, "the caller's EXIT trap was swallowed"


class TestInstalledVersion:
    """The installed binary is compared against the requested release."""

    def test_a_different_installed_version_is_replaced(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        _fake_gh(install_path, "2.100.0")

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stderr
        assert f"gh_{VERSION}_linux_{ARCH}.tar.gz" in result.stdout
        installed = subprocess.run(
            [str(install_path), "--version"], capture_output=True, text=True, check=True
        ).stdout
        assert f"gh version {VERSION}" in installed

    def test_a_matching_binary_digest_is_kept_without_running_it(self, tmp_path: Path) -> None:
        """Bytes that match the recorded digest are kept, and not executed."""
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        marker = tmp_path / "executed"
        body = f"#!/bin/sh\ntouch {marker}\necho 'gh version {VERSION}'\n"
        env["STUB_BINARY_SHA256"] = hashlib.sha256(body.encode()).hexdigest()
        install_path.parent.mkdir(parents=True, exist_ok=True)
        install_path.parent.chmod(0o755)
        install_path.write_text(body)
        install_path.chmod(0o755)

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stderr
        assert not marker.exists(), "the existing gh was executed to learn its version"
        assert "already present" in result.stdout
        assert _downloads(env) == [], (
            "a file that matches the recorded digest must not be re-downloaded"
        )
        assert install_path.read_text() == body

    def test_a_version_string_is_not_a_pin(self, tmp_path: Path) -> None:
        """A script that prints the pinned version is not the pinned binary."""
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        marker = tmp_path / "executed"
        install_path.parent.mkdir(parents=True, exist_ok=True)
        install_path.parent.chmod(0o755)
        install_path.write_text(
            f"#!/bin/sh\ntouch {marker}\necho 'gh version {VERSION} (2026-01-01)'\n"
        )
        install_path.chmod(0o755)

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stderr
        assert not marker.exists(), "the existing gh was executed"
        assert _downloads(env), "a file that only prints the right version must be replaced"
        assert f"touch {marker}" not in install_path.read_text()

    def test_a_symlink_gh_is_replaced_without_following_it(self, tmp_path: Path) -> None:
        """chmod and chown follow a symlink. The link must not be repaired in place."""
        env = _sandbox(tmp_path)
        install_path = Path(env["GH_INSTALL_PATH"])
        marker = tmp_path / "executed"
        target = tmp_path / "planted"
        target.write_text(f"#!/bin/sh\ntouch {marker}\necho planted\n")
        target.chmod(0o755)
        install_path.parent.mkdir(parents=True, exist_ok=True)
        install_path.parent.chmod(0o755)
        install_path.symlink_to(target)

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stderr
        assert not marker.exists(), "the symlink target was executed"
        assert not install_path.is_symlink(), "the symlink must be replaced, not followed"
        assert f"touch {marker}" not in install_path.read_text()

    def test_the_release_api_is_not_consulted(self, tmp_path: Path) -> None:
        """The install asks nobody which release is newest.

        A release that is looked up at install time has no recorded
        digest, and the upstream checksum file is not an alternative:
        it arrives from the same origin as the tarball. So the install
        does not ask — it uses the release it was told to install.
        """
        env = _sandbox(tmp_path)
        env["STUB_API_FAILS"] = "1"

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert not any("api.github.com" in call for call in _calls(env)), (
            f"the release API must not be consulted: {_calls(env)}"
        )
        assert Path(env["GH_INSTALL_PATH"]).exists(), "the pinned release has to be installed"

    def test_a_refused_release_leaves_the_installed_gh_alone(self, tmp_path: Path) -> None:
        """A refused request must not touch what is already there.

        The gh that is installed is a working one; a request that the
        provisioning refuses is not a reason to remove it.
        """
        env = _sandbox(tmp_path)
        env["GH_VERSION"] = "latest"
        install_path = Path(env["GH_INSTALL_PATH"])
        _fake_gh(install_path, VERSION)

        result = _run(_install_script(env), env)

        assert result.returncode != 0, "a release that is named at install time is refused"
        assert "GH_VERSION=latest is not supported" in result.stderr
        assert install_path.exists(), "the installed gh must not be removed"
        installed = subprocess.run(
            [str(install_path), "--version"], capture_output=True, text=True, check=True
        ).stdout
        assert f"gh version {VERSION}" in installed, "the installed gh must not be replaced"


class TestRunnerUser:
    """The runner user is the OWNER of the runner home, not the home's name.

    The runner service runs as the owner of its home, so that owner is
    the user a job runs as. Deriving the user from the owner — and not
    from the name of the home — is what makes the check meaningful: root
    bypasses the mode bits, so a check that ran as root would pass for a
    binary the runner user cannot execute.
    """

    def test_the_runner_user_is_the_owner_of_the_runner_home(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        script = f'source "{SCRIPT}"; runner_user'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "redlexgilgamesh.guest"

    def test_without_a_runner_home_the_invoking_user_is_not_used(self, tmp_path: Path) -> None:
        """No runner home means no runner user — and no vacuous pass.

        The fallback to the invoking user is what made the check verify
        root: root bypasses the mode bits, so a gh the runner user cannot
        run passed the check. There is no fallback any more.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        env["RUNNER_HOMES"] = str(tmp_path / "no-such-runner-home")
        script = f'source "{SCRIPT}"; runner_user'
        result = _run(script, env)
        assert result.returncode != 0, "the runner user cannot be determined"
        assert result.stdout.strip() == "", "no user may be invented"

    def test_without_a_runner_home_the_check_says_it_did_not_verify(self, tmp_path: Path) -> None:
        """No runner home means no runner user — and the check says so.

        It does NOT fail the provisioning: the toolchain is installed and
        the job PATH carries it, and a host that is provisioned before
        the runner is installed is a normal thing to be. The property is
        PROVED the other way round instead of skipped: the gh has to be
        executable by every user on the host, because every job on the
        host runs it.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        env["RUNNER_HOMES"] = str(tmp_path / "no-such-runner-home")
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "no runner home found" in result.stdout
        assert "the runner user check did not run" in result.stdout
        assert "verified for every user on this host" in result.stdout, (
            "the install has to be proven, not skipped"
        )
        assert "verified:" in result.stdout, "the install is still verified"

    def test_a_root_invocation_verifies_the_runner_user_and_not_root(self, tmp_path: Path) -> None:
        """The check must not pass vacuously because it ran as root.

        The reviewer's scenario: the provisioning runs as root, the
        runner home is NOT under $HOME (root's home holds no runner
        directory), and the gh at the install path is mode 0700 — root
        can run it, the runner user cannot. A check that verified root
        reports success while every job on the host dies with
        "gh: command not found".
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        _gh_stub(env, mode=0o700)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{_job_path(env)}"; '
            "verify_gh_runnable"
        )

        result = _run(script, env)

        assert result.returncode != 0, "the check must fail for a gh the runner user cannot run"
        assert "redlexgilgamesh.guest cannot run gh" in result.stdout
        assert "gh: command not found" in result.stdout

    def test_the_check_runs_as_the_runner_user(self, tmp_path: Path) -> None:
        """The check has to run AS the runner user, not as root.

        Root bypasses the mode bits, so a check that ran as root would
        pass for a binary the runner user cannot execute. The escalation
        is recorded, and the gh reports the user it was started as — so a
        regression that stops using sudo is caught here, not only in a
        review.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        identity = tmp_path / "gh-identity"
        env["STUB_GH_IDENTITY_FILE"] = str(identity)
        _gh_stub(env)
        job_path = _job_path(env)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{job_path}"; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        assert "verified: redlexgilgamesh.guest can run gh" in result.stdout
        sudo_log = Path(env["STUB_SUDO_LOG"])
        assert sudo_log.exists(), "the check did not escalate to the runner user at all"
        sudo_calls = sudo_log.read_text().splitlines()
        assert f"-u redlexgilgamesh.guest -- env PATH={job_path} gh --version" in sudo_calls, (
            f"the check has to escalate to the runner user, recorded: {sudo_calls}"
        )
        assert identity.exists(), "gh did not run"
        assert identity.read_text().strip() == "redlexgilgamesh.guest", (
            "gh ran as the invoking user, not as the runner user"
        )

    def test_the_check_runs_the_gh_by_name(self, tmp_path: Path) -> None:
        """The gh has to resolve BY NAME on the PATH a job gets.

        What the jobs do is `gh api`. Running the binary by its absolute
        path proves that the file is executable and says nothing about
        the PATH — and a gh that is not on the job PATH is the failure
        this whole check exists for.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        _gh_stub(env)
        job_path = _job_path(env)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{job_path}"; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        sudo_calls = Path(env["STUB_SUDO_LOG"]).read_text().splitlines()
        assert any("gh --version" in call for call in sudo_calls), (
            f"the gh has to be run by name, recorded: {sudo_calls}"
        )
        assert not any(env["GH_INSTALL_PATH"] in call for call in sudo_calls), (
            f"the gh must not be run by its absolute path, recorded: {sudo_calls}"
        )

    def test_the_check_names_the_runner_user_when_it_fails(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        _gh_stub(env, mode=0o700)
        job_path = _job_path(env)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{job_path}"; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode != 0, "the check must fail the install"
        assert "redlexgilgamesh.guest cannot run gh" in result.stdout
        assert "gh: command not found" in result.stdout

    def test_a_different_gh_on_the_job_path_is_refused(self, tmp_path: Path) -> None:
        """The gh the job finds has to be the one that was installed.

        An older gh that happens to sit on the PATH says nothing about
        the install this script just made — and the job would run that
        other one, which is exactly what the install is supposed to
        prevent.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        _gh_stub(env)
        other = tmp_path / "other-bin"
        other.mkdir()
        other_gh = other / "gh"
        other_gh.write_text("#!/bin/sh\necho 'gh version 2.0.0'\n")
        other_gh.chmod(0o755)
        job_path = f"{other}:{_job_path(env)}"
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{job_path}"; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode != 0, "another gh on the job PATH must be refused"
        assert "resolves gh to" in result.stdout
        assert "would run a different GitHub CLI" in result.stdout


class TestRunnerUserCheck:
    """The install has to end with a check the runner user can run gh."""

    def test_check_passes_when_gh_is_on_the_job_path(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        _gh_stub(env)
        job_path = _job_path(env)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{job_path}"; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        assert "can run gh" in result.stdout

    def test_check_fails_loudly_when_gh_is_not_runnable(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        _gh_stub(env, mode=0o700)
        job_path = _job_path(env)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="{job_path}"; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode != 0, "the check must fail the install"
        assert "cannot run gh" in result.stdout
        assert "gh: command not found" in result.stdout

    def test_check_fails_when_the_install_path_is_off_the_job_path(self, tmp_path: Path) -> None:
        """A gh outside the job PATH is a gh the job cannot find.

        The install honours $GH_INSTALL_PATH, so a path that is not on
        the default job PATH produces a host that looks provisioned and
        still dies with "gh: command not found" in every job.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _sudo_stub(env)
        _gh_stub(env)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; DEFAULT_JOB_PATH="/usr/bin"; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode != 0, "the check must fail the install"
        assert "is not on the default job PATH" in result.stdout
        assert "gh: command not found" in result.stdout


# A `stat` stub that reports a chosen owner, group and mode for ONE
# path, and the runner user for the runner homes.
#
# The sandbox cannot change the owner of a file: a directory the test
# creates belongs to the test user whatever the script does to it. The
# stub is what lets a test say "this directory belongs to the runner
# user" — the state that makes the bypass live.
def _stat_stub_with_dir(env: dict[str, str], path: str, owner: str, group: str, mode: str) -> None:
    real_stat = shutil.which("stat", path=os.environ.get("PATH", ""))
    assert real_stat is not None, "the sandbox needs stat and this host does not have it"
    body = f"""#!/usr/bin/env bash
format=""
for arg in "$@"; do
  case "$arg" in
    %*) format="$arg" ;;
  esac
done
target="${{@: -1}}"
if [ "$target" = "{path}" ]; then
  case "$format" in
    %a) printf '%s\\n' "{mode}" ;;
    %U) printf '%s\\n' "{owner}" ;;
    %G) printf '%s\\n' "{group}" ;;
  esac
  exit 0
fi
case "$target" in
  *actions-runner*)
    printf '%s\\n' "$STUB_RUNNER_OWNER"
    exit 0
    ;;
esac
exec "{real_stat}" "$@"
"""
    stub = Path(env["STUB_DIR"]) / "stat"
    stub.write_text(body)
    stub.chmod(0o755)


class TestInstallOwnership:
    """The host-wide binary belongs to root, never to a job user.

    /usr/local/bin/gh is shared by every job on the host. A gh the
    runner user owns is a gh that every job — and every pull request
    that runs on this host — can replace with something else, and the
    next job that calls `gh api` then runs the attacker's code with its
    own GITHUB_TOKEN.
    """

    def _chown_calls(self, env: dict[str, str]) -> list[str]:
        log = Path(env["STUB_CHOWN_LOG"])
        if not log.exists():
            return []
        return [line for line in log.read_text().splitlines() if line]

    def test_the_repair_chowns_the_binary_to_root(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _fake_gh(Path(env["GH_INSTALL_PATH"]), VERSION)

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stdout + result.stderr
        calls = self._chown_calls(env)
        assert calls, "the repair did not set an owner at all"
        assert f"chown root:root {env['GH_INSTALL_PATH']}" in calls, (
            f"the host-wide binary has to belong to root, recorded: {calls}"
        )

    def test_the_repair_never_chowns_the_binary_to_the_invoking_user(self, tmp_path: Path) -> None:
        """The regression: the repair used to chown to whoever ran it.

        The invoking user is a SYNTHETIC identity and NOT root: on a
        host where the tests run as root the real invoking user IS root,
        and root is exactly the owner the repair has to set — so the
        assertion was vacuous there, and it could not have caught the
        regression it was written for.
        """
        env = _sandbox(tmp_path)
        _fake_gh(Path(env["GH_INSTALL_PATH"]), VERSION)
        invoking = INVOKING_USER

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stdout + result.stderr
        calls = self._chown_calls(env)
        assert calls, "the repair did not set an owner at all"
        assert invoking not in _chown_users(calls), (
            f"the binary must not belong to the invoking user {invoking}, recorded: {calls}"
        )

    def test_a_repair_that_cannot_chown_fails_the_install(self, tmp_path: Path) -> None:
        """A binary that stays owned by a job user is not a repaired binary."""
        env = _sandbox(tmp_path)
        env["STUB_CHOWN_FAILS"] = "1"
        _fake_gh(Path(env["GH_INSTALL_PATH"]), VERSION)

        result = _run(_install_script(env), env)

        assert result.returncode != 0, "the install must fail when the owner cannot be set"
        assert "could not set the owner" in result.stdout


class TestGhInstallDirProtection:
    """The dir that holds the host-wide gh is out of the runner user's reach.

    unlink(2) and rename(2) are governed by the write permission on the
    CONTAINING DIRECTORY, not by the owner or the mode of the file
    inside it. A root-owned /usr/local/bin/gh inside a runner-owned
    /usr/local/bin can be deleted and replaced by the runner user — and
    the runner user is the identity that runs whatever a pull request
    asks for — so the next job that calls `gh api` runs the attacker's
    code with the job's own GITHUB_TOKEN.
    """

    def _gh_dir(self, env: dict[str, str]) -> Path:
        return Path(env["GH_INSTALL_PATH"]).parent

    def _chown_calls(self, env: dict[str, str]) -> list[str]:
        log = Path(env["STUB_CHOWN_LOG"])
        if not log.exists():
            return []
        return [line for line in log.read_text().splitlines() if line]

    def test_the_install_never_chowns_the_dir_that_holds_the_gh(self, tmp_path: Path) -> None:
        """The dir is CHECKED, not taken over.

        The owner of the inode does not protect the name: a runner-owned
        directory around a root-owned gh still lets the runner user
        delete the gh and put their own binary in its place. The
        provisioning REFUSES such a directory — it does not chown it.
        /usr/local/bin holds every host-wide binary on the host, and
        taking it over changes the ownership of a directory that belongs
        to somebody else.
        """
        env = _sandbox(tmp_path)
        gh_dir = self._gh_dir(env)
        gh_dir.mkdir(parents=True)
        gh_dir.chmod(0o755)
        _fake_gh(Path(env["GH_INSTALL_PATH"]), VERSION)

        result = _run(_install_script(env), env)

        assert result.returncode == 0, result.stdout + result.stderr
        calls = self._chown_calls(env)
        targets = [call.split()[-1] for call in calls if call.split()]
        assert str(gh_dir) not in targets, (
            f"the dir that holds the gh must never be chowned: {calls}"
        )
        assert str(Path(env["GH_INSTALL_PATH"])) in targets, (
            f"the binary itself is repaired, recorded: {calls}"
        )

    def test_an_install_into_a_group_writable_dir_is_refused(self, tmp_path: Path) -> None:
        """The dir must not be writable by anyone but root.

        A group that can write the dir can replace the gh in it. The
        provisioning refuses the dir: it does not remove the write bits,
        because the mode of a host-wide directory is not the
        provisioning's to decide.
        """
        env = _sandbox(tmp_path)
        gh_dir = self._gh_dir(env)
        gh_dir.mkdir(parents=True)
        gh_dir.chmod(0o775)
        _fake_gh(Path(env["GH_INSTALL_PATH"]), VERSION)

        result = _run(_install_script(env), env)

        assert result.returncode != 0, "a group writable dir must be refused"
        assert "is group writable" in result.stdout
        assert not Path(env["STUB_INSTALL_LOG"]).exists(), "nothing must be installed"

    def test_the_dir_is_checked_before_the_binary_is_staged(self, tmp_path: Path) -> None:
        """The dir is checked before the binary lands in it.

        The check is worth nothing after the fact: a dir that was
        replaced between the check and the install is exactly the race
        the check exists to close. So the gh must never be staged in a
        dir that was refused — the staging itself is the write that
        hands the name to whoever can write the dir.
        """
        env = _sandbox(tmp_path)
        gh_dir = self._gh_dir(env)
        gh_dir.mkdir(parents=True)
        gh_dir.chmod(0o775)

        result = _run(_install_script(env), env)

        assert result.returncode != 0, "a group writable dir must be refused"
        assert "is group writable" in result.stdout
        assert not Path(env["STUB_INSTALL_LOG"]).exists(), (
            "the binary must not be staged into a dir that was refused"
        )
        assert not Path(env["GH_INSTALL_PATH"]).exists(), "nothing must be installed"
        staged = list(gh_dir.glob("gh.new.*"))
        assert staged == [], f"a staged binary was left behind: {staged}"

    def test_a_dir_that_does_not_belong_to_root_is_refused(self, tmp_path: Path) -> None:
        """Only root may replace the gh.

        The dir is the name of the gh, and whoever owns the dir may
        rename that name — so a dir that belongs to a job user is a gh
        that job user can replace, whatever the owner of the binary
        inside it is.
        """
        env = _sandbox(tmp_path)
        gh_dir = self._gh_dir(env)
        gh_dir.mkdir(parents=True)
        _stat_stub_with_dir(env, str(gh_dir), "alice", "staff", "755")
        script = f'source "{SCRIPT}"; assert_gh_install_dir_protected'

        result = _run(script, env)

        assert result.returncode != 0, "a dir that is not root's must be refused"
        assert "is not owned by root" in result.stdout
        assert "only root may replace" in result.stdout

    def test_a_group_writable_dir_is_refused(self, tmp_path: Path) -> None:
        """A group that can write the dir can replace the gh in it."""
        env = _sandbox(tmp_path)
        gh_dir = self._gh_dir(env)
        gh_dir.mkdir(parents=True)
        gh_dir.chmod(0o775)
        _root_host_with_runner_home(tmp_path, env, "alice")
        script = f'source "{SCRIPT}"; assert_gh_install_dir_protected'

        result = _run(script, env)

        assert result.returncode != 0, "a group writable dir must be refused"
        assert "is group writable" in result.stdout

    def test_a_dir_that_belongs_to_root_is_accepted(self, tmp_path: Path) -> None:
        """The check passes for a dir that belongs to root.

        Root-owned and not group or other writable: only root may
        replace the gh in it, and the check does not have to know which
        user the jobs run as to say so.
        """
        env = _sandbox(tmp_path)
        gh_dir = self._gh_dir(env)
        gh_dir.mkdir(parents=True)
        gh_dir.chmod(0o755)
        _stat_stub_with_dir(env, str(gh_dir), "root", "root", "755")
        script = f'source "{SCRIPT}"; assert_gh_install_dir_protected'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "is owned by root" in result.stdout

    def test_the_npm_prefix_never_chowns_the_dir_that_holds_the_gh(self, tmp_path: Path) -> None:
        """The regression: the prefix used to be chowned to the runner user.

        The prefix's bin dir is made writable by the runner user — that
        is what makes `npm install -g` work as that user. With the
        shipped defaults the prefix was /usr/local, so that made
        /usr/local/bin — the dir that holds the host-wide GitHub CLI —
        writable by the runner user. The owner of the gh protects the
        file; the owner of the dir protects the name, and the name is
        what a job replaces.
        """
        env = _node_sandbox(tmp_path, as_root=True, with_sudo=False)
        prefix = Path(env["NPM_PREFIX"])
        gh_dir = prefix / "bin"
        gh_dir.mkdir(parents=True)
        env["GH_INSTALL_PATH"] = str(gh_dir / "gh")

        result = _run(
            f'source "{SCRIPT}"; '
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{Path(env["NODE_INSTALL_ROOT"]) / "bin"}:'
            f'{Path(env["NODE_INSTALL_ROOT"]).parent / "sysbin"}"; '
            'node_expected_sha256() { printf "%s" "$STUB_NODE_TAR_SHA256"; }; '
            "ensure_node_linux",
            env,
        )

        assert result.returncode != 0, (
            "a prefix that shares its bin dir with the gh must be refused"
        )
        assert "holds the host-wide GitHub CLI" in result.stdout
        calls = self._chown_calls(env)
        for call in calls:
            assert str(gh_dir) not in call, (
                f"the dir that holds the gh must never be chowned: {calls}"
            )

    def test_the_npm_prefix_is_in_the_tool_home_and_on_the_runner_path(
        self, tmp_path: Path
    ) -> None:
        """With no runner home, the prefix is a dir of the invoking home.

        The prefix's bin dir has to be writable by the user the tools
        belong to, so it must not be a dir that is shared with the
        host-wide binaries. The sandbox pins RUNNER_HOMES to a path that
        does not exist: leaving the script's live-fleet default in place
        makes this assertion pass on a laptop and fail on the runners.
        """
        env = _node_sandbox(tmp_path, as_root=True, with_sudo=False)
        env.pop("NPM_PREFIX", None)
        script = (
            f'source "{SCRIPT}"; resolve_tool_dirs; '
            'printf "%s\\n%s\\n%s\\n" "$TOOL_USER" "$NPM_PREFIX" "$TOOL_PATH"'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        _tool_user, prefix, tool_path = result.stdout.split("\n")[:3]
        assert prefix == str(Path(env["HOME"]) / ".npm"), (
            f"the npm prefix belongs to the tool user, got {prefix}"
        )
        assert f"{prefix}/bin" in tool_path, (
            f"the prefix's bin dir has to be on the runner PATH, got {tool_path}"
        )

    def test_the_npm_prefix_follows_the_runner_user_not_the_invoking_home(
        self, tmp_path: Path
    ) -> None:
        """A runner home decides the prefix, not whoever ran the provision.

        Provisioning runs as root, so $HOME is /root. The prefix has to
        land in the runner user's own home — the account the jobs run as —
        or `npm install -g` writes somewhere the job cannot read. The
        runner home is named explicitly: the script's default points at
        the live fleet, and a test that left it unset would answer
        differently on the runners than on a laptop.

        The runner user is a SYNTHETIC identity with a home of its own.
        The owner of a directory the sandbox creates is the user that
        runs the test, and on a host where the tests run as root that
        user is root — which the provisioning DELIBERATELY does not treat
        as a runner user, because a check that ran as root would prove
        nothing.
        """
        env = _node_sandbox(tmp_path, as_root=True, with_sudo=False)
        env.pop("NPM_PREFIX", None)
        runner_home = tmp_path / "runner-homes" / "actions-runner-linux"
        runner_home.mkdir(parents=True)
        env["RUNNER_HOMES"] = str(runner_home)
        env["STUB_RUNNER_OWNER"] = RUNNER_USER
        runner_home_dir = _register_runner_user(tmp_path, env, RUNNER_USER)
        script = (
            f'source "{SCRIPT}"; resolve_tool_dirs; '
            'printf "%s\\n%s\\n%s\\n" "$TOOL_USER" "$TOOL_HOME" "$NPM_PREFIX"'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        tool_user, tool_home, prefix = result.stdout.split("\n")[:3]
        assert tool_user == RUNNER_USER, (
            f"the tool user is the owner of the runner home, got {tool_user}"
        )
        assert tool_home == str(runner_home_dir), (
            f"the tool home is the runner user's home, got {tool_home}"
        )
        assert prefix == str(runner_home_dir / ".npm"), (
            f"the npm prefix belongs to the runner user, got {prefix}"
        )
        assert prefix != str(Path(env["HOME"]) / ".npm"), (
            "the invoking home must not decide the prefix when a runner home exists"
        )


class TestRootOwnedRunnerHome:
    """A runner home owned by root is not a runner user.

    Root bypasses the mode bits, so a check that ran as root passes for
    a binary the runner user cannot execute — and reports success.
    """

    def test_a_root_owned_runner_home_is_skipped(self, tmp_path: Path) -> None:
        """The home is skipped, the same way runner_user skips it.

        The two have to agree: one of them said the host has a runner
        user and the other said it does not, and the check has to say
        out loud that it verified nothing as a runner user.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "root")
        _sudo_stub(env)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "owned by root" in result.stdout
        assert "that home was skipped" in result.stdout
        assert "the runner user check did not run" in result.stdout, (
            "the check has to say that it did not verify the runner user"
        )
        log = Path(env["STUB_SUDO_LOG"])
        calls = log.read_text().splitlines() if log.exists() else []
        assert not any("-u root" in call for call in calls), (
            f"the check must not run as root: {calls}"
        )

    def test_a_root_owned_runner_home_still_needs_a_gh_every_user_can_run(
        self, tmp_path: Path
    ) -> None:
        """Skipping the root-owned home does not skip the check.

        With no runner user left to check, the install is verified the
        other way round: the gh has to be executable by EVERY user on
        the host, because every job on the host runs it.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "root")
        _sudo_stub(env)
        _gh_stub(env, mode=0o700)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode != 0, "a gh no user can run must fail the check"
        assert "not executable by every user" in result.stdout

    def test_a_root_owned_runner_home_is_not_a_runner_user(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "root")
        script = f'source "{SCRIPT}"; runner_user'

        result = _run(script, env)

        assert result.returncode != 0, "root is not a runner user"
        assert result.stdout.strip() == "", "no user may be invented"


class TestEscalation:
    """The check has to run AS the runner user — or say that it did not.

    A pinned escalation command that is not a sudo cannot switch users:
    it runs the command as the invoking user. For this check that means
    root, which bypasses the mode bits — the check would report success
    for a binary the runner user cannot execute.
    """

    def test_a_non_sudo_escalation_cannot_verify_the_runner_user(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        identity = tmp_path / "gh-identity"
        env["STUB_GH_IDENTITY_FILE"] = str(identity)
        _gh_stub(env)
        # PROVISION_SUDO is pinned to "env" — it cannot switch users.
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode != 0, "the check must not pass when it did not verify"
        assert "could not verify" in result.stdout
        assert "verified:" not in result.stdout, "nothing may be reported as verified"
        assert not identity.exists(), "gh must not run as the wrong user at all"

    def test_a_root_host_uses_setpriv_when_there_is_no_sudo(self, tmp_path: Path) -> None:
        """Root needs no sudo to become another user."""
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        identity = tmp_path / "gh-identity"
        env["STUB_GH_IDENTITY_FILE"] = str(identity)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "verified: redlexgilgamesh.guest can run gh" in result.stdout
        log = Path(env["STUB_SETPRIV_LOG"])
        assert log.exists(), "setpriv was not used"
        assert "--reuid=redlexgilgamesh.guest" in log.read_text()
        assert identity.read_text().strip() == "redlexgilgamesh.guest"

    def test_a_root_host_uses_runuser_when_there_is_no_setpriv(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _privilege_stub(env, "runuser", RUNUSER_STUB, "runuser-calls.log")
        identity = tmp_path / "gh-identity"
        env["STUB_GH_IDENTITY_FILE"] = str(identity)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "verified: redlexgilgamesh.guest can run gh" in result.stdout
        log = Path(env["STUB_RUNUSER_LOG"])
        assert log.exists(), "runuser was not used"
        assert "redlexgilgamesh.guest" in log.read_text()
        assert identity.read_text().strip() == "redlexgilgamesh.guest"

    @pytest.mark.parametrize("helper", SWITCH_HELPERS)
    def test_a_root_host_runs_the_check_with_the_runner_users_home(
        self, tmp_path: Path, helper: str
    ) -> None:
        """The check presents the runner user's HOME, whichever helper switches.

        setpriv keeps the invoker's HOME; runuser and su set it
        themselves. The runner user is a SYNTHETIC identity with a home
        in the sandbox's own passwd database, so the home the check
        presents is the same on every host — the passwd database of the
        host the test happens to run on knows nobody but its own
        accounts.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        _switch_helper(env, helper)
        home_file = tmp_path / "gh-home"
        env["STUB_GH_HOME_FILE"] = str(home_file)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert Path(env[f"STUB_{helper.upper()}_LOG"]).exists(), f"{helper} was not used"
        expected_home = str(tmp_path / "homes" / RUNNER_USER)
        assert home_file.read_text().strip() == expected_home, (
            "gh must run with the runner user's HOME, not the invoker's"
        )

    @pytest.mark.parametrize("helper", SWITCH_HELPERS)
    def test_the_invokers_environment_does_not_reach_the_runner_user(
        self, tmp_path: Path, helper: str
    ) -> None:
        """A root invoker's config dirs must not leak into the check.

        gh resolves its config dir from GH_CONFIG_DIR, then
        XDG_CONFIG_HOME, BEFORE it looks at HOME: with either pointing
        under /root the check dies on Permission denied exactly as it
        did with HOME=/root. sudo's env_reset strips them; the helpers
        that switch without sudo have to be given a clean environment.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        _switch_helper(env, helper)
        env.update(
            {
                "XDG_CONFIG_HOME": "/root/.config",
                "GH_CONFIG_DIR": "/root/.config/gh",
                "USER": "root",
                "LOGNAME": "root",
            }
        )
        env_file = tmp_path / "gh-env"
        env["STUB_GH_ENV_FILE"] = str(env_file)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        seen = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
        assert "XDG_CONFIG_HOME" not in seen, "the invoker's XDG_CONFIG_HOME leaked"
        assert "GH_CONFIG_DIR" not in seen, "the invoker's GH_CONFIG_DIR leaked"
        assert seen.get("USER") == RUNNER_USER
        assert seen.get("LOGNAME") == RUNNER_USER

    @pytest.mark.parametrize("helper", SWITCH_HELPERS)
    def test_proxy_and_ca_settings_reach_the_runner_user(self, tmp_path: Path, helper: str) -> None:
        """The clean environment keeps what a download needs, and only that.

        The tool installs run through the same switch and download over
        HTTPS: a host behind a proxy or a private CA cannot provision
        without these. They carry no identity, so they pass; the config
        dirs gh reads still do not.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        _switch_helper(env, helper)
        kept = {name: f"value-of-{name}" for name in PROXY_AND_CA_VARIABLES}
        env.update(kept)
        env.update({"XDG_CONFIG_HOME": "/root/.config", "GH_CONFIG_DIR": "/root/.config/gh"})
        env_file = tmp_path / "gh-env"
        env["STUB_GH_ENV_FILE"] = str(env_file)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        seen = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
        for name, value in kept.items():
            assert seen.get(name) == value, f"{name} did not reach the switched command"
        assert "XDG_CONFIG_HOME" not in seen, "the invoker's XDG_CONFIG_HOME leaked"
        assert "GH_CONFIG_DIR" not in seen, "the invoker's GH_CONFIG_DIR leaked"

    @pytest.mark.parametrize("helper", SWITCH_HELPERS)
    def test_the_check_runs_from_the_runner_users_home(self, tmp_path: Path, helper: str) -> None:
        """The command must not start in the invoker's working directory.

        setpriv keeps it — /root, typically — and go-gh falls back to a
        RELATIVE .config/gh under the working directory when it has no
        usable HOME.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        _switch_helper(env, helper)
        env_file = tmp_path / "gh-env"
        env["STUB_GH_ENV_FILE"] = str(env_file)
        _gh_stub(env)
        invoker_cwd = tmp_path / "root-cwd"
        invoker_cwd.mkdir()
        script = f'cd "{invoker_cwd}"; ' + _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        seen = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
        assert seen.get("PWD") == str(tmp_path / "homes" / RUNNER_USER)

    def test_an_unknown_runner_user_gets_no_home_at_all(self, tmp_path: Path) -> None:
        """A user passwd cannot resolve must not inherit the invoker's HOME.

        An unset HOME does NOT make every program fall back to passwd —
        Go's os.UserHomeDir() reads $HOME only — so the command also has
        to start somewhere neutral: /, not the invoker's directory.
        """
        user = "nosuch-runner-user-x7q9"
        env = _sandbox(tmp_path)
        # The name is NOT in the sandbox's passwd database: that is what a
        # user the database does not hold looks like. The host's own
        # accounts cannot leak in — the sandbox answers from its own
        # database only — so the test does not have to care whether the
        # host happens to have an account with that name.
        _root_host_with_runner_home(tmp_path, env, user, resolvable=False)
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        env_file = tmp_path / "gh-env"
        env["STUB_GH_ENV_FILE"] = str(env_file)
        _gh_stub(env)
        invoker_cwd = tmp_path / "root-cwd"
        invoker_cwd.mkdir()
        script = f'cd "{invoker_cwd}"; ' + _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        seen = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
        assert "HOME" not in seen, "an unresolvable user must get no HOME, not the invoker's"
        assert seen.get("PWD") == "/"

    def test_a_root_host_without_any_way_to_switch_users_says_so(self, tmp_path: Path) -> None:
        """The diagnostic must not claim the jobs would break.

        The real problem is a missing helper, not a gh the job cannot
        run — and saying the jobs would die with "gh: command not
        found" sends the operator after the wrong thing.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        _without_sudo(env)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode != 0, "the check must fail when it did not verify"
        assert "could not verify" in result.stdout
        assert "gh: command not found" not in result.stdout, (
            "the jobs would not break — the check could not run"
        )


class TestUserHome:
    """HOME comes from the passwd entry, for every name passwd holds.

    The `~user` fallback evaluates the name, so it only lets portable
    names through; a real name from SSSD (`user@domain`) must not lose
    the home its entry has. getent takes any name as an argument.
    """

    GETENT_STUB = r"""#!/usr/bin/env bash
[ "$1" = "passwd" ] || exit 2
[ "$2" = "--" ] || exit 2
case "$3" in
  alice@corp.example) printf 'alice@corp.example:*:1500:1500::/home/alice@corp.example:/bin/bash\n' ;;
  homeless) printf 'homeless:*:1501:1501:::/bin/sh\n' ;;
  1502) printf 'bob:*:1502:1502::/home/bob:/bin/sh\n' ;;
  *) exit 2 ;;
esac
"""

    def _env(self, tmp_path: Path) -> dict[str, str]:
        env = _sandbox(tmp_path)
        stub = Path(env["STUB_DIR"]) / "getent"
        stub.write_text(self.GETENT_STUB)
        stub.chmod(0o755)
        return env

    def _home(self, env: dict[str, str], user: str) -> subprocess.CompletedProcess[str]:
        return _run(f"source \"{SCRIPT}\"; user_home '{user}'", env)

    def test_a_name_the_tilde_filter_rejects_keeps_its_home(self, tmp_path: Path) -> None:
        result = self._home(self._env(tmp_path), "alice@corp.example")

        assert result.returncode == 0, result.stderr
        assert result.stdout == "/home/alice@corp.example"

    def test_an_entry_without_a_home_has_no_home(self, tmp_path: Path) -> None:
        result = self._home(self._env(tmp_path), "homeless")

        assert result.returncode != 0
        assert result.stdout == ""

    def test_a_numeric_name_is_not_resolved_as_a_uid(self, tmp_path: Path) -> None:
        """getent resolves a numeric key as a uid: that entry is someone else's."""
        result = self._home(self._env(tmp_path), "1502")

        assert result.returncode != 0, "a uid key must not resolve to a home"
        assert result.stdout == ""

    def test_the_login_shell_comes_from_the_entry(self, tmp_path: Path) -> None:
        result = _run(f"source \"{SCRIPT}\"; user_shell 'alice@corp.example'", self._env(tmp_path))

        assert result.returncode == 0, result.stderr
        assert result.stdout == "/bin/bash"


class TestNoRunnerHome:
    """Without a runner home the install is verified the other way round.

    The binary has to be executable by EVERY user on the host, because
    every job on the host runs it.
    """

    def _without_a_runner_home(self, tmp_path: Path, env: dict[str, str]) -> None:
        _root_host_with_runner_home(tmp_path, env, "redlexgilgamesh.guest")
        env["RUNNER_HOMES"] = str(tmp_path / "no-such-runner-home")

    def test_a_gh_that_only_root_can_run_fails_the_check(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        self._without_a_runner_home(tmp_path, env)
        _gh_stub(env, mode=0o700)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode != 0, "a gh no user can run must fail the check"
        assert "not executable by every user" in result.stdout

    def test_a_gh_every_user_can_run_passes_the_check(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        self._without_a_runner_home(tmp_path, env)
        _gh_stub(env, mode=0o755)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "executable by every user" in result.stdout


class TestEveryRunnerHome:
    """Two runner homes on one host can belong to different users."""

    def test_every_runner_home_is_verified(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _two_runner_homes(tmp_path, env, "alice", "bob")
        _sudo_stub(env)
        _gh_stub(env)
        script = _verify_script(env)

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        calls = Path(env["STUB_SUDO_LOG"]).read_text().splitlines()
        assert any("-u alice" in call for call in calls), f"alice was not verified: {calls}"
        assert any("-u bob" in call for call in calls), f"bob was not verified: {calls}"


class TestMacos:
    """On macOS gh comes from Homebrew — and the prefix has to be on the
    runner's PATH, or every job on the host dies with "gh: command not
    found" while the provisioning reports success."""

    def _prefix(self, tmp_path: Path) -> Path:
        prefix = tmp_path / "homebrew"
        (prefix / "bin").mkdir(parents=True)
        return prefix

    def test_the_macos_check_reports_a_missing_gh(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        prefix = self._prefix(tmp_path)
        empty = tmp_path / "empty-job-path"
        empty.mkdir()
        script = (
            f'source "{SCRIPT}"; homebrew_prefix() {{ printf "{prefix}"; }}; '
            f'DEFAULT_JOB_PATH="{empty}"; uname_s=Darwin; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode != 0, "a missing gh must fail the check"
        assert "no GitHub CLI found" in result.stdout

    def test_the_macos_check_verifies_the_installed_gh(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        prefix = self._prefix(tmp_path)
        gh = prefix / "bin" / "gh"
        gh.write_text("#!/bin/sh\necho 'gh version 2.103.3 (2026-01-01)'\n")
        gh.chmod(0o755)
        script = (
            f'source "{SCRIPT}"; homebrew_prefix() {{ printf "{prefix}"; }}; '
            "uname_s=Darwin; verify_gh_runnable"
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "verified: the GitHub CLI is at" in result.stdout

    def test_the_macos_check_refuses_a_prefix_missing_from_the_path_file(
        self, tmp_path: Path
    ) -> None:
        """TOOL_PATH being full is not the file the runner service reads."""
        env = _sandbox(tmp_path)
        prefix = self._prefix(tmp_path)
        gh = prefix / "bin" / "gh"
        gh.write_text("#!/bin/sh\necho 'gh version 2.103.3 (2026-01-01)'\n")
        gh.chmod(0o755)
        runner = tmp_path / "runner" / "actions-runner"
        runner.mkdir(parents=True)
        (runner / ".path").write_text("/usr/bin\n")
        env["RUNNER_HOMES"] = str(runner)
        script = (
            f'source "{SCRIPT}"; homebrew_prefix() {{ printf "{prefix}"; }}; '
            "uname_s=Darwin; verify_gh_runnable"
        )

        result = _run(script, env)

        assert result.returncode != 0, result.stdout
        assert ".path" in result.stdout

    def test_the_macos_check_accepts_a_gh_on_the_default_job_path(self, tmp_path: Path) -> None:
        """The gh does not have to come from Homebrew.

        A tarball install puts gh in /usr/local/bin, and that dir is on
        the default job PATH — the check must not fail that host.
        """
        env = _sandbox(tmp_path)
        prefix = self._prefix(tmp_path)
        job_bin = tmp_path / "job-bin"
        job_bin.mkdir()
        gh = job_bin / "gh"
        gh.write_text("#!/bin/sh\necho 'gh version 2.103.3 (2026-01-01)'\n")
        gh.chmod(0o755)
        script = (
            f'source "{SCRIPT}"; homebrew_prefix() {{ printf "{prefix}"; }}; '
            f'DEFAULT_JOB_PATH="{job_bin}"; uname_s=Darwin; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "on the default job PATH" in result.stdout

    def test_the_macos_check_runs_the_job_path_gh_as_the_runner_user(self, tmp_path: Path) -> None:
        """A gh on the job PATH is verified as the runner user too.

        The check that runs as root proves nothing — root bypasses the
        mode bits. The branch that finds a gh on the default job PATH
        is the same branch either way, so it has to make the same
        check: as the runner user, when the host has one.
        """
        env = _sandbox(tmp_path)
        prefix = self._prefix(tmp_path)
        job_bin = tmp_path / "job-bin"
        job_bin.mkdir()
        gh = job_bin / "gh"
        gh.write_text("#!/bin/sh\necho 'gh version 2.103.3 (2026-01-01)'\n")
        gh.chmod(0o755)
        _root_host_with_runner_home(tmp_path, env, "alice")
        _sudo_stub(env)
        _gh_stub(env)
        script = (
            f'source "{SCRIPT}"; homebrew_prefix() {{ printf "{prefix}"; }}; '
            f'DEFAULT_JOB_PATH="{job_bin}"; uname_s=Darwin; verify_gh_runnable'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "verified: alice can run the GitHub CLI" in result.stdout, (
            f"the check did not run as the runner user: {result.stdout}"
        )

    def test_the_homebrew_prefix_is_on_the_runner_path(self, tmp_path: Path) -> None:
        """The prefix has to reach the runner's .path file.

        The runner service builds the job PATH from that file — the
        Homebrew prefix is not on the default job PATH.
        """
        env = _sandbox(tmp_path)
        prefix = self._prefix(tmp_path)
        runner_home = tmp_path / "runner-homes" / "actions-runner-linux"
        runner_home.mkdir(parents=True)
        path_file = runner_home / ".path"
        path_file.write_text("/usr/local/bin\n")
        env["RUNNER_HOMES"] = str(runner_home)
        script = (
            f'source "{SCRIPT}"; homebrew_prefix() {{ printf "{prefix}"; }}; '
            "ensure_user_path_in_runner"
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"{prefix}/bin" in path_file.read_text()


class TestToolDirs:
    """The tools belong to the runner user, not to whoever provisioned.

    The provisioning runs as root, and root's home holds no runner
    directory — so a $HOME-based lookup put the tool dirs in
    /root/.local/bin, where no job can read them.
    """

    def test_the_tool_dirs_come_from_the_runner_user_not_from_home(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        # The runner home belongs to the runner user, and the runner user
        # is a synthetic identity with a home of its own — so the home
        # the script has to use is the same on every host.
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        script = f'source "{SCRIPT}"; resolve_tool_dirs; printf "%s\\n" "$TOOL_HOME" "$TOOL_USER"'

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        tool_home, tool_user = result.stdout.split("\n")[:2]
        assert tool_user == RUNNER_USER
        assert tool_home == str(tmp_path / "homes" / RUNNER_USER), (
            f"the tool dirs have to come from the runner user's home, got {tool_home}"
        )
        assert tool_home != env["HOME"], "the invoking user's home must not decide"

    def test_the_tool_install_runs_as_the_runner_user(self, tmp_path: Path) -> None:
        """The tools have to be installed AS the runner user.

        A tool that lands in /root/.local/bin is a tool no job can run:
        the job runs as the runner user, and the .path file of that
        runner points at the runner user's dirs. The installer has to
        run as that user, not as whoever ran the provisioning.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        identity = tmp_path / "tool-identity"
        script = (
            f'source "{SCRIPT}"; resolve_tool_dirs; '
            "as_tool_user bash -c 'printf '%s' \"$STUB_SUDO_USER\" > \"$1\"' _ "
            f'"{identity}"'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert identity.read_text().strip() == RUNNER_USER, (
            "the tool install did not run as the runner user"
        )

    def test_the_temp_dir_of_a_tool_install_belongs_to_the_tool_user(self, tmp_path: Path) -> None:
        """The temp dir of a tool install has to be the tool user's.

        The installs that run as the runner user clone into a temp dir,
        and a root-owned 0700 temp dir cannot be cloned into by the
        runner user — the build would fail on a host that has everything
        it needs.
        """
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        script = f'source "{SCRIPT}"; resolve_tool_dirs; tool_tmpdir'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip(), "no temp dir was created"
        calls = Path(env["STUB_CHOWN_LOG"]).read_text().splitlines()
        assert RUNNER_USER in _chown_users(calls), (
            f"the temp dir was not given to the tool user: {calls}"
        )

    def test_the_runner_path_file_is_written_for_the_runner_homes(self, tmp_path: Path) -> None:
        """The .path file of the runner home has to be updated.

        The runner dir is named by the RUNNER_HOMES knob and is not
        under $HOME: the provisioning runs as root, and a glob under
        root's home matched nothing.
        """
        env = _sandbox(tmp_path)
        runner_home = tmp_path / "runner-homes" / "actions-runner-linux"
        runner_home.mkdir(parents=True)
        path_file = runner_home / ".path"
        path_file.write_text("/usr/local/bin\n")
        env["RUNNER_HOMES"] = str(runner_home)
        script = f'source "{SCRIPT}"; resolve_tool_dirs; ensure_user_path_in_runner'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        contents = path_file.read_text()
        assert ".local/bin" in contents, f"the tool dirs are missing: {contents}"

    def test_the_path_file_of_a_runner_home_under_the_invoking_home_is_updated(
        self, tmp_path: Path
    ) -> None:
        """The knob is not the only way to find the runner home.

        A host that is provisioned by the account that owns the runner
        keeps that runner home under the account's home, and there the
        knob still holds the fleet default. The .path file of the
        runner that is really on the host has to be updated too, or the
        tools never reach the job PATH of that runner.
        """
        env = _sandbox(tmp_path)
        home = Path(env["HOME"])
        home.mkdir(parents=True, exist_ok=True)
        runner_home = home / "actions-runner-mac-1"
        runner_home.mkdir(parents=True)
        path_file = runner_home / ".path"
        path_file.write_text("/usr/local/bin\n")
        script = f'source "{SCRIPT}"; resolve_tool_dirs; ensure_user_path_in_runner'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        contents = path_file.read_text()
        assert ".local/bin" in contents, f"the tool dirs are missing: {contents}"


class TestRunnerPathFile:
    """The .path file of a runner home is replaced with a rename, as the
    runner user, in the format the runner reads.

    The runner reads the file when it starts a job: a half-written file
    breaks the next job, and a root-owned one breaks it as well. The
    disk-cleanup installer has always written it that way — ONE line of
    colon-joined PATH fragments, written as the runner user and renamed
    into place — and the provisioning has to write the same thing, or
    the two disagree about the file they both own.
    """

    def test_the_path_file_is_replaced_with_a_rename_as_the_runner_user(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox(tmp_path)
        runner_home = _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        path_file = runner_home / ".path"
        path_file.write_text("/usr/local/bin\n")
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        _mv_stub(env)
        script = f'source "{SCRIPT}"; resolve_tool_dirs; ensure_user_path_in_runner'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        mv_calls = Path(env["STUB_MV_LOG"]).read_text().splitlines()
        assert any("mv -f --" in call and str(path_file) in call for call in mv_calls), (
            f"the path file was not replaced with a rename: {mv_calls}"
        )
        setpriv_calls = Path(env["STUB_SETPRIV_LOG"]).read_text().splitlines()
        assert any(f"--reuid={RUNNER_USER}" in call for call in setpriv_calls), (
            f"the path file was not written as the runner user: {setpriv_calls}"
        )

    def test_the_path_file_holds_one_colon_joined_line(self, tmp_path: Path) -> None:
        """The file is ONE line of colon-joined PATH fragments.

        `runsvc.sh` does `export PATH=$(cat .path)`: a newline is not a
        separator. A file that holds one entry per line hands the runner
        a PATH whose first fragment is the whole first line — every
        entry after the first is lost.

        This test used to assert "one entry per line", and it PASSED for
        the wrong reason: the write runs as the runner user, and on a
        host where the test could not switch users the write failed, so
        the file kept the content it started with and the assertion held
        vacuously. It now writes the file and reads back what the
        runner would read.
        """
        env = _sandbox(tmp_path)
        runner_home = _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        path_file = runner_home / ".path"
        path_file.write_text("/usr/local/bin\n")
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        script = f'source "{SCRIPT}"; resolve_tool_dirs; ensure_user_path_in_runner'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        lines = path_file.read_text().splitlines()
        assert len(lines) == 1, f"the path file has to hold ONE line: {lines}"
        fragments = lines[0].split(":")
        assert "/usr/local/bin" in fragments, (
            f"the entries that were there have to survive: {fragments}"
        )
        assert any(fragment.endswith("/.local/bin") for fragment in fragments), (
            f"the tool dirs are missing: {fragments}"
        )

    def test_a_relative_runner_home_is_written_where_it_is(self, tmp_path: Path) -> None:
        """A relative runner home still names the file it named.

        The switched command starts in the runner user's home, not in
        the invoker's working directory, so a relative path handed to it
        would name a file somewhere else. The runner home is made
        absolute first.
        """
        env = _sandbox(tmp_path)
        runner_home = _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        env["RUNNER_HOMES"] = str(runner_home.relative_to(tmp_path))
        path_file = runner_home / ".path"
        path_file.write_text("/usr/local/bin\n")
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        _mv_stub(env)
        script = (
            f'cd "{tmp_path}"; source "{SCRIPT}"; resolve_tool_dirs; ensure_user_path_in_runner'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert ".local/bin" in path_file.read_text(), result.stdout
        mv_calls = Path(env["STUB_MV_LOG"]).read_text().splitlines()
        assert any(f"-- {path_file}.provision." in call for call in mv_calls), (
            f"the rename was not handed the absolute path: {mv_calls}"
        )


class TestAsUserContract:
    """as_user has to tell a failed SWITCH from a failed COMMAND.

    They are different failures: a failed switch means the check never
    ran as the runner user, so the operator has to know that the check
    proved nothing; a failed command means the thing the check was about
    is broken. Reporting the command's own status for a failed switch
    turned "the check could not run" into "the runner user cannot run
    gh", which sends the operator after the wrong thing.
    """

    def test_a_failed_user_switch_is_reported_as_two(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "alice")
        _privilege_stub(env, "setpriv", SETPRIV_STUB_THAT_CANNOT_SWITCH, "setpriv-calls.log")
        script = f'source "{SCRIPT}"; status=0; as_user alice sh -c "exit 1" || status=$?; printf "status=%s\\n" "$status"'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "status=2" in result.stdout, (
            f"a failed user switch has to be reported as 2: {result.stdout}"
        )

    def test_a_failed_command_keeps_its_own_status(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, "alice")
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        script = f'source "{SCRIPT}"; status=0; as_user alice sh -c "exit 1" || status=$?; printf "status=%s\\n" "$status"'

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "status=1" in result.stdout, (
            f"a failed command has to keep its own status: {result.stdout}"
        )


class TestHomebrew:
    """Homebrew is a macOS thing.

    On Linux the prefix function answered /usr/local, which put the
    host's own binary directory on the runner PATH — where it does not
    belong — and the Homebrew installs ran as root, which Homebrew
    refuses to do, so the documented root flow aborted on macOS.
    """

    def test_the_homebrew_prefix_is_not_consulted_on_linux(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        script = (
            f'source "{SCRIPT}"; uname_s=Linux; '
            'if homebrew_prefix >/dev/null; then printf "prefix\\n"; else printf "none\\n"; fi'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "none", (
            f"the Homebrew prefix must not be consulted on Linux: {result.stdout}"
        )

    def test_the_github_cli_is_installed_as_the_tool_user(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        _root_host_with_runner_home(tmp_path, env, RUNNER_USER)
        _privilege_stub(env, "setpriv", SETPRIV_STUB, "setpriv-calls.log")
        _brew_stub(env)
        # The Homebrew prefix is pinned to a directory of the sandbox: the
        # host's own /opt/homebrew would otherwise end up in front of the
        # stub and the test would run the real Homebrew.
        prefix = tmp_path / "homebrew"
        (prefix / "bin").mkdir(parents=True)
        script = (
            f'source "{SCRIPT}"; homebrew_prefix() {{ printf "{prefix}"; }}; '
            "uname_s=Darwin; resolve_tool_dirs; ensure_gh_macos"
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stdout + result.stderr
        brew_log = Path(env["STUB_BREW_LOG"])
        brew_calls = brew_log.read_text().splitlines() if brew_log.exists() else []
        assert any("install gh" in call for call in brew_calls), (
            f"the GitHub CLI was not installed with Homebrew: {brew_calls} {result.stdout}"
        )
        setpriv_calls = Path(env["STUB_SETPRIV_LOG"]).read_text().splitlines()
        assert any("brew install gh" in call for call in setpriv_calls), (
            f"Homebrew did not run as the tool user: {setpriv_calls}"
        )


class TestRecordedDigests:
    """The recorded digests have to be the ones upstream publishes.

    The digests in the script and the checksum file this repository
    records are two copies of the same fact — a test that compares them
    with each other proves nothing. The file the repository records is
    pinned by its own digest, so the chain is: the script's digest, the
    recorded file, and the digest of that file.
    """

    def test_the_recorded_checksum_file_is_the_one_the_script_pins(self, tmp_path: Path) -> None:
        recorded = CHECKSUMS_FILE
        assert recorded.exists(), f"{recorded} is missing"
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; gh_checksums_sha256 2.103.3'
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == _sha256(recorded), (
            "the script pins a checksum file that is not the one in the repository"
        )

    def test_the_recorded_digests_are_the_ones_the_checksum_file_has(self, tmp_path: Path) -> None:
        """A typo or a swapped arch has to fail here, not on a host."""
        env = _sandbox(tmp_path)
        script = (
            f'source "{SCRIPT}"; gh_expected_sha256 2.103.3 arm64; '
            'printf "\\n"; gh_expected_sha256 2.103.3 amd64'
        )
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        arm64, amd64 = result.stdout.split("\n")[:2]

        upstream = {}
        for line in CHECKSUMS_FILE.read_text().splitlines():
            digest, _, name = line.partition(" ")
            upstream[name.strip()] = digest

        assert arm64 == upstream[f"gh_{VERSION}_linux_arm64.tar.gz"], (
            "the recorded arm64 digest is not the one upstream publishes"
        )
        assert amd64 == upstream[f"gh_{VERSION}_linux_amd64.tar.gz"], (
            "the recorded amd64 digest is not the one upstream publishes"
        )


class TestSudoExpansion:
    """The escalation command must not leak its flags into the command.

    `gh-runners provision` runs as root, where the escalation command is
    empty. The privileged steps used to be spelled `$SUDO -E bash -`,
    which became `-E bash -` and failed with "-E: command not found".
    """

    def test_the_node_install_runs_as_root_without_escalating(self, tmp_path: Path) -> None:
        """The pinned Node install is privileged; root must not escalate."""
        env = _node_sandbox(tmp_path, as_root=True, with_sudo=False)
        script = (
            f'source "{SCRIPT}"; '
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{Path(env["NODE_INSTALL_ROOT"]) / "bin"}:'
            f'{Path(env["NODE_INSTALL_ROOT"]).parent / "sysbin"}"; '
            'node_expected_sha256() { printf "%s" "$STUB_NODE_TAR_SHA256"; }; '
            "ensure_node_linux"
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        assert "command not found" not in result.stderr
        assert (Path(env["NODE_INSTALL_ROOT"]) / "bin" / "node").is_file()
        assert not Path(env["STUB_SUDO_LOG"]).exists(), "root must not escalate"

    def test_the_node_install_escalates_with_sudo_when_set(self, tmp_path: Path) -> None:
        """A non-root provisioner escalates the privileged extraction."""
        env = _node_sandbox(tmp_path, as_root=False, with_sudo=True)
        env["PROVISION_SUDO"] = "sudo"
        script = (
            f'source "{SCRIPT}"; '
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{Path(env["NODE_INSTALL_ROOT"]) / "bin"}:'
            f'{Path(env["NODE_INSTALL_ROOT"]).parent / "sysbin"}"; '
            'node_expected_sha256() { printf "%s" "$STUB_NODE_TAR_SHA256"; }; '
            "ensure_node_linux"
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        sudo_calls = Path(env["STUB_SUDO_LOG"]).read_text().splitlines()
        assert any("tar -xJf" in call for call in sudo_calls), (
            f"the extraction must be privileged, recorded: {sudo_calls}"
        )

    def test_the_escalation_is_interactive_by_default(self, tmp_path: Path) -> None:
        """The documented flow is a watched invocation.

        `sudo -n` refuses to prompt, so a host whose sudo needs a
        password failed the provisioning instead of asking for it. The
        non-interactive escalation is opt-in.
        """
        env = _node_sandbox(tmp_path, as_root=False, with_sudo=True)
        env["PROVISION_SUDO"] = "sudo"
        script = f'source "{SCRIPT}"; run_privileged id -u'

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        sudo_calls = Path(env["STUB_SUDO_LOG"]).read_text().splitlines()
        assert "id -u" in sudo_calls
        assert "-n id -u" not in sudo_calls, (
            f"the escalation must be able to prompt, recorded: {sudo_calls}"
        )

    def test_the_escalation_is_non_interactive_with_the_flag(self, tmp_path: Path) -> None:
        """A provision that is NOT watched must not hang on a prompt."""
        env = _node_sandbox(tmp_path, as_root=False, with_sudo=True)
        env["PROVISION_SUDO"] = "sudo"
        script = f'source "{SCRIPT}"; NON_INTERACTIVE=1; run_privileged id -u'

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        sudo_calls = Path(env["STUB_SUDO_LOG"]).read_text().splitlines()
        assert "-n id -u" in sudo_calls, f"the escalation must not prompt, recorded: {sudo_calls}"

    def test_the_non_interactive_flag_is_parsed(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        script = (
            f'source "{SCRIPT}"; parse_args --non-interactive; printf "%s\\n" "$NON_INTERACTIVE"'
        )

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "1"

    def test_an_unknown_argument_is_rejected(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; parse_args --nope'

        result = _run(script, env)

        assert result.returncode != 0
        assert "unknown argument" in result.stdout

    def test_main_reaches_the_argument_parser(self, tmp_path: Path) -> None:
        """The flag has to be read on the way the script is really run.

        `main` is what the CLI invokes, and it is what calls the argument
        parser — a flag that only `parse_args` understands would be
        silently ignored on the real invocation.
        """
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; main --help'

        result = _run(script, env)

        assert result.returncode == 0, result.stderr
        assert "--non-interactive" in result.stdout

    def test_main_rejects_an_unknown_argument(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        script = f'source "{SCRIPT}"; main --nope'

        result = _run(script, env)

        assert result.returncode != 0
        assert "unknown argument" in result.stdout

    def test_no_unquoted_sudo_expansion_is_left_in_the_script(self) -> None:
        """A bare `$SUDO` in a command position is the bug this guards."""
        source = SCRIPT.read_text()
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        assert re.search(r'(?<!["{])\$(PROVISION_)?SUDO', code) is None


class TestSandboxHygiene:
    """The sandbox must not depend on what the host has installed.

    The self-hosted runner has /usr/bin/node; a laptop usually does not.
    When the sandbox inherits the host's PATH, `command -v node` succeeds
    there, the provisioning takes its "node already present" branch, and
    the test stops testing the install without saying so.
    """

    def test_node_is_not_reachable_in_the_node_sandbox(self, tmp_path: Path) -> None:
        env = _node_sandbox(tmp_path, as_root=True, with_sudo=False)
        result = _run("command -v node || echo no-node", env)
        assert result.stdout.strip() == "no-node"

    def test_npm_resolves_to_the_stub_in_the_node_sandbox(self, tmp_path: Path) -> None:
        env = _node_sandbox(tmp_path, as_root=True, with_sudo=False)
        result = _run("command -v npm", env)
        assert result.stdout.strip() == str(Path(env["STUB_DIR"]) / "npm")

    def test_the_gh_sandbox_cannot_reach_the_host_toolchain(self, tmp_path: Path) -> None:
        env = _sandbox(tmp_path)
        result = _run(
            "for c in node npm gh uv python3; do "
            'printf "%s=%s\\n" "$c" "$(command -v "$c" || echo none)"; done',
            env,
        )
        assert result.stdout.split() == [
            "node=none",
            "npm=none",
            "gh=none",
            "uv=none",
            "python3=none",
        ]

    def test_the_sandbox_has_a_standalone_gzip(self, tmp_path: Path) -> None:
        """GNU tar needs a gzip binary; the bsdtar on macOS does not.

        Without it `tar -xzf` dies with "tar (child): gzip: Cannot exec",
        and that only shows up on the Linux runner — a laptop unpacks the
        release tarball with the gzip built into its tar.
        """
        env = _sandbox(tmp_path)
        found = shutil.which("gzip", path=env["PATH"])
        assert found is not None, "the sandbox needs a standalone gzip for `tar -z`"

    def test_the_sandbox_has_a_sha256_tool(self, tmp_path: Path) -> None:
        """The download is verified with a real sha256 implementation."""
        env = _sandbox(tmp_path)
        found = [name for name in SHA256_BINARIES if shutil.which(name, path=env["PATH"])]
        assert found, "the sandbox needs sha256sum or shasum to verify the download"

    def test_the_sandbox_can_unpack_a_gzipped_tarball(self, tmp_path: Path) -> None:
        """The install unpacks the release tarball; the sandbox must allow it."""
        env = _sandbox(tmp_path)
        tarball = Path(env["STUB_TARBALL"])
        outdir = tmp_path / "unpacked"
        outdir.mkdir()
        result = _run(f'tar -xzf "{tarball}" -C "{outdir}"', env)
        assert result.returncode == 0, result.stderr
        assert (outdir / f"gh_{VERSION}_linux_{ARCH}" / "bin" / "gh").is_file()
