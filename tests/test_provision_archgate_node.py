"""Sandbox and contract tests for the reviewed Archgate (ARCHGATE_BIN) and
pinned Node 26 provisioning added for issue #116.

Covers:
- the recorded Archgate 0.63.0 / Node 26.15.1 pins match the reviewed
  trust anchors (issue #116, `.superman/ci/tool-assets.json) and the
  pins the CI images carry;
- `ensure_archgate` downloads the per-platform archive, verifies the
  digests (binary digest too on linux/arm64), installs root-owned 0755
  at `/usr/local/bin/archgate` and is idempotent;
- `ensure_node_linux` provisions pinned Node 26.15.1 and replaces a
  stale Node whose major is not 26;
- explicit `RUNNER_HOMES` entries fail closed when missing or
  unconfigured;
- the runner `.env` gains and verifies `ARCHGATE_BIN` next to `SUPERMAN_DENO_BIN`;
- the container images export `ARCHGATE_BIN` at runtime.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "github_runners_for_repo" / "scripts" / "provision-host.sh"
COLIMA_DOCKERFILE = ROOT / "scripts" / "colima-ci" / "Dockerfile"
COLIMA_ENTRYPOINT = ROOT / "scripts" / "colima-ci" / "colima-entrypoint.sh"
CI_BASE_DOCKERFILE = ROOT / "scripts" / "ci-images" / "profiles" / "base" / "Dockerfile"
CI_BASE_JOB_DOCKERFILE = ROOT / "scripts" / "ci-images" / "job-profiles" / "base" / "Dockerfile"
PROFILES_ROOT = ROOT / "scripts" / "ci-images" / "profiles"
JOB_PROFILES_ROOT = ROOT / "scripts" / "ci-images" / "job-profiles"

ARCHGATE_VERSION = "0.63.0"
NODE_VERSION = "26.15.1"

# Reviewed trust anchors from issue #116 / .superman/ci/tool-assets.json.
ARCHGATE_ARCHIVE_SHA256 = {
    "darwin-arm64": "96df56739d237ef80952ea6702d926e2b5462cb98708d7c7689b7057046d1310",
    "linux-x64": "cafbb67308b06df13a03c6e5409026de9694d2092de439613d5946198fad1cd1",
    "linux-arm64": "df4947b90150fe5e19fc6eb636892e61ece6a0af279a485163c09577ae30d08a",
}
ARCHGATE_BINARY_SHA256 = {
    "linux-arm64": "a029e324126ae2e2635a50fb6d8715ab1e1d4b6c5f8ec070a77d6d4c080e285d",
}
NODE_ARCHIVE_SHA256 = {
    "linux-x64": "382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae",
    "linux-arm64": "47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420",
}

REQUIRED_BINARIES = (
    "bash",
    "cat",
    "chmod",
    "cut",
    "dirname",
    "env",
    "grep",
    # GNU tar shells out to a standalone gzip for `-z`; bsdtar on macOS has
    # gzip built in, so omitting gzip passes on macOS and fails on Linux.
    "gzip",
    "head",
    "install",
    "mkdir",
    "mktemp",
    "mv",
    "rm",
    "sed",
    "sh",
    "stat",
    "tar",
    "tr",
    "uname",
)
SHA256_BINARIES = ("sha256sum", "shasum")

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
printf '%s\\n' "$url" >> "$STUB_CURL_LOG"
case "$url" in
  *archgate*)
    cat "$STUB_ARCHGATE_TAR" > "$out"
    ;;
  *nodejs.org/dist/*)
    cat "$STUB_NODE_TAR" > "$out"
    ;;
  *)
    printf 'unexpected url: %s\\n' "$url" >&2
    exit 22
    ;;
esac
"""

CHOWN_STUB = """#!/usr/bin/env bash
printf 'chown %s\\n' "$*" >> "$STUB_CHOWN_LOG"
exit 0
"""

NOOP_STUB = """#!/usr/bin/env bash
exit 0
"""

ID_STUB = """#!/usr/bin/env bash
want=""
target=""
for arg in "$@"; do
  case "$arg" in
    -u) want="uid" ;;
    -un|-nu) want="name" ;;
    -g) want="gid" ;;
    -gn|-ng) want="group" ;;
    *) target="$arg" ;;
  esac
done
if [ "${target:-}" = "root" ]; then
  set -- root 0 0 root
elif [ -n "${target:-}" ]; then
  set -- "$target" 1001 1001 "$target"
else
  set -- runneruser 1001 1001 runneruser
fi
case "$want" in
  name) printf '%s\\n' "$1" ;;
  uid) printf '%s\\n' "$2" ;;
  gid) printf '%s\\n' "$3" ;;
  group) printf '%s\\n' "$4" ;;
  *) printf 'uid=%s(%s) gid=%s(%s)\\n' "$2" "$1" "$3" "$4" ;;
esac
"""

STAT_STUB = """#!/usr/bin/env bash
format=""
target="${@: -1}"
for arg in "$@"; do
  case "$arg" in
    %*) format="$arg" ;;
  esac
done
case "$format" in
  %U | %Su)
    case "$target" in
      *actions-runner*/.env | */runner-home/.env)
        printf '%s\\n' "${STUB_ENV_FILE_OWNER:-${STUB_RUNNER_OWNER:-runneruser}}"
        exit 0
        ;;
      "${STUB_NODE_ROOT_DIR:-}" | "${STUB_NODE_ROOT_DIR_REAL:-}" | \\
      "${STUB_ROOT_BIN_DIR:-}" | "${STUB_ROOT_BIN_DIR_REAL:-}")
        printf '%s\\n' root
        exit 0
        ;;
      *actions-runner* | */runner-home)
        printf '%s\\n' "${STUB_RUNNER_OWNER:-runneruser}"
        exit 0
        ;;
    esac
    ;;
esac
exec "{real_stat}" "$@"
"""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_archgate_tar(
    tmp_path: Path,
    version: str = ARCHGATE_VERSION,
    *,
    member_name: str = "archgate",
) -> tuple[Path, str, str]:
    script = (f'#!/bin/sh\nprintf "archgate {version} (superman-reviewed)\\n"\nexit 0\n').encode()
    tar_path = tmp_path / "archgate-fixture.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        info = tarfile.TarInfo(member_name)
        info.size = len(script)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(script))
    return tar_path, _sha256_bytes(tar_path.read_bytes()), _sha256_bytes(script)


def _make_node_tar(tmp_path: Path, version: str = NODE_VERSION) -> tuple[Path, str]:
    """A fake official Node archive with the node-v<version>-linux-<arch> layout."""
    node_script = f"#!/bin/sh\nprintf 'v{version}\\n'\n".encode()
    npm_cli = "#!/usr/bin/env node\nconsole.log('npm');\n".encode()
    tar_path = tmp_path / f"node-v{version}-linux-fake.tar.xz"
    root = f"node-v{version}-linux-fake"
    with tarfile.open(tar_path, "w:xz") as tf:
        for name, data, mode in (
            (f"{root}/bin/node", node_script, 0o755),
            (f"{root}/bin/npm", npm_cli, 0o755),
            (f"{root}/lib/node_modules/npm/bin/npm-cli.js", npm_cli, 0o755),
            (f"{root}/include/node/node.h", b"/* headers */\n", 0o644),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))
    return tar_path, _sha256_bytes(tar_path.read_bytes())


def _sandbox_env(
    tmp_path: Path,
    *,
    include_curl: bool = True,
    include_tar: bool = True,
    include_gzip: bool = True,
    include_node: bool = False,
    include_python3: bool = False,
) -> dict[str, str]:
    stub_dir = tmp_path / "stubs"
    sysbin = tmp_path / "sysbin"
    stub_dir.mkdir(exist_ok=True)
    sysbin.mkdir(exist_ok=True)

    host_path = os.environ.get("PATH", "")
    for name in REQUIRED_BINARIES:
        if name == "tar" and not include_tar:
            continue
        if name == "gzip" and not include_gzip:
            continue
        target = shutil.which(name, path=host_path)
        assert target is not None, f"missing required host binary {name}"
        link = sysbin / name
        if not link.exists():
            link.symlink_to(target)
    for name in SHA256_BINARIES:
        target = shutil.which(name, path=host_path)
        if target and not (sysbin / name).exists():
            (sysbin / name).symlink_to(target)
    # GNU tar (Linux) shells out to the xz program for -J; bsdtar (macOS)
    # has lzma built in. Link it when the host has it.
    if (xz := shutil.which("xz", path=host_path)) and not (sysbin / "xz").exists():
        (sysbin / "xz").symlink_to(xz)
    if include_node and shutil.which("node", path=host_path):
        (sysbin / "node").symlink_to(shutil.which("node", path=host_path))
    if include_python3 and shutil.which("python3", path=host_path):
        (sysbin / "python3").symlink_to(shutil.which("python3", path=host_path))

    stubs: list[tuple[str, str]] = [
        ("chown", CHOWN_STUB),
        ("id", ID_STUB),
        ("npm", NOOP_STUB),
        ("apt-get", NOOP_STUB),
    ]
    if include_curl:
        stubs.append(("curl", CURL_STUB))
    for name, content in stubs:
        p = stub_dir / name
        p.write_text(content)
        p.chmod(0o755)

    real_stat = shutil.which("stat", path=host_path)
    assert real_stat is not None
    stat_p = stub_dir / "stat"
    stat_p.write_text(STAT_STUB.replace("{real_stat}", real_stat))
    stat_p.chmod(0o755)

    root_bin = tmp_path / "usr-local-bin"
    root_bin.mkdir(exist_ok=True, mode=0o755)
    node_root = tmp_path / "usr-local-node"
    node_root.mkdir(exist_ok=True, mode=0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    runner_home = home / "runner-home"
    runner_home.mkdir(exist_ok=True)
    (runner_home / ".path").write_text(f"{root_bin}:{sysbin}\n")

    ag_tar, ag_tar_sha, ag_bin_sha = _make_archgate_tar(tmp_path)
    node_tar, node_tar_sha = _make_node_tar(tmp_path)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{stub_dir}{os.pathsep}{sysbin}",
            "HOME": str(home),
            "PROVISION_SUDO": "env",
            "DENO_INSTALL_PATH": str(root_bin / "deno"),
            "ARCHGATE_INSTALL_PATH": str(root_bin / "archgate"),
            "SUPERMAN_INSTALL_PATH": str(root_bin / "superman"),
            "SUPERMAN_INSTALL_ROOT": str(tmp_path / "usr-local-lib" / "superman"),
            "NODE_INSTALL_ROOT": str(node_root),
            "NODE_VERSION": NODE_VERSION,
            "RUNNER_HOMES": str(runner_home),
            "RUNNER_HOME_PARENTS": "",
            "STUB_CURL_LOG": str(tmp_path / "curl.log"),
            "STUB_CHOWN_LOG": str(tmp_path / "chown.log"),
            "STUB_ARCHGATE_TAR": str(ag_tar),
            "STUB_ARCHGATE_TAR_SHA256": ag_tar_sha,
            "STUB_ARCHGATE_BIN_SHA256": ag_bin_sha,
            "STUB_NODE_TAR": str(node_tar),
            "STUB_NODE_TAR_SHA256": node_tar_sha,
            "STUB_ROOT_BIN_DIR": str(root_bin),
            "STUB_ROOT_BIN_DIR_REAL": str(root_bin.resolve()),
            "STUB_NODE_ROOT_DIR": str(node_root),
            "STUB_NODE_ROOT_DIR_REAL": str(node_root.resolve()),
            "STUB_SYSBIN": str(sysbin),
            "STUB_RUNNER_OWNER": "runneruser",
        }
    )
    env.pop("SUPERMAN_APP_KEY_PATH", None)
    env.pop("SUPERMAN_DENO_BIN", None)
    env.pop("ARCHGATE_BIN", None)
    return env


def _run_bash(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _override_pins() -> str:
    return (
        'archgate_expected_sha256() { printf "%s" "$STUB_ARCHGATE_TAR_SHA256"; }; '
        'archgate_binary_sha256() { printf "%s" "$STUB_ARCHGATE_BIN_SHA256"; }; '
        'node_expected_sha256() { printf "%s" "$STUB_NODE_TAR_SHA256"; }; '
    )


def _job_path(env: dict[str, str]) -> str:
    return (
        f"{Path(env['ARCHGATE_INSTALL_PATH']).parent}:"
        f"{Path(env['NODE_INSTALL_ROOT']) / 'bin'}:"
        f"{env['STUB_SYSBIN']}"
    )


class TestPinnedArchgateAndNodeAnchors:
    """The recorded pins match the reviewed trust anchors and the CI images."""

    @pytest.mark.parametrize("platform", sorted(ARCHGATE_ARCHIVE_SHA256))
    def test_provision_host_archgate_archive_digests_match_reviewed_pins(
        self, tmp_path: Path, platform: str
    ) -> None:
        env = _sandbox_env(tmp_path)
        res = _run_bash(
            f'source "{PROVISION}"; '
            f'printf "%s" "$(archgate_expected_sha256 "{ARCHGATE_VERSION}" "{platform}")"',
            env,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout == ARCHGATE_ARCHIVE_SHA256[platform]

    def test_provision_host_archgate_linux_arm64_binary_digest_matches(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        res = _run_bash(
            f'source "{PROVISION}"; '
            f'printf "%s" "$(archgate_binary_sha256 "{ARCHGATE_VERSION}" "linux-arm64")"',
            env,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout == ARCHGATE_BINARY_SHA256["linux-arm64"]

    def test_provision_host_archgate_has_no_binary_digest_on_upstream_platforms(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        res = _run_bash(
            f'source "{PROVISION}"; archgate_binary_sha256 "{ARCHGATE_VERSION}" "linux-x64"',
            env,
        )
        assert res.returncode != 0

    @pytest.mark.parametrize("platform", sorted(NODE_ARCHIVE_SHA256))
    def test_provision_host_node_digests_match_reviewed_pins(
        self, tmp_path: Path, platform: str
    ) -> None:
        env = _sandbox_env(tmp_path)
        res = _run_bash(
            f'source "{PROVISION}"; '
            f'printf "%s" "$(node_expected_sha256 "{NODE_VERSION}" "{platform}")"',
            env,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout == NODE_ARCHIVE_SHA256[platform]

    def test_pins_match_the_ci_images(self) -> None:
        """provision-host.sh, colima-ci, ci-base, and ci-base-job agree."""
        colima = COLIMA_DOCKERFILE.read_text()
        assert f"ARG ARCHGATE_VERSION={ARCHGATE_VERSION}" in colima
        assert f"ARCHGATE_SHA256={ARCHGATE_ARCHIVE_SHA256['linux-x64']}" in colima
        assert f"ARG NODE_VERSION={NODE_VERSION}" in colima
        assert f"NODE_SHA256={NODE_ARCHIVE_SHA256['linux-x64']}" in colima
        for base_dockerfile in (CI_BASE_DOCKERFILE, CI_BASE_JOB_DOCKERFILE):
            base_text = base_dockerfile.read_text()
            assert f"ARG ARCHGATE_VERSION={ARCHGATE_VERSION}" in base_text
            assert f"ARCHGATE_SHA256_AMD64={ARCHGATE_ARCHIVE_SHA256['linux-x64']}" in base_text
            assert f"ARCHGATE_SHA256_ARM64={ARCHGATE_ARCHIVE_SHA256['linux-arm64']}" in base_text
            assert f"NODE_SHA256_AMD64={NODE_ARCHIVE_SHA256['linux-x64']}" in base_text
            assert f"NODE_SHA256_ARM64={NODE_ARCHIVE_SHA256['linux-arm64']}" in base_text

    def test_images_export_archgate_bin_at_runtime(self) -> None:
        for root_dockerfile in (
            COLIMA_DOCKERFILE,
            CI_BASE_DOCKERFILE,
            CI_BASE_JOB_DOCKERFILE,
        ):
            text = root_dockerfile.read_text()
            assert "ARCHGATE_BIN=/usr/local/bin/archgate" in text, root_dockerfile
            assert 'test -x "$ARCHGATE_BIN"' in text, root_dockerfile

        runner_dockerfiles = sorted(PROFILES_ROOT.glob("*/Dockerfile"))
        job_dockerfiles = sorted(JOB_PROFILES_ROOT.glob("*/Dockerfile"))
        assert CI_BASE_DOCKERFILE in runner_dockerfiles
        assert CI_BASE_JOB_DOCKERFILE in job_dockerfiles

        # Derived profiles in either family inherit the base ENV; none may unset it.
        for dockerfile_path in (*runner_dockerfiles, *job_dockerfiles):
            if dockerfile_path in (CI_BASE_DOCKERFILE, CI_BASE_JOB_DOCKERFILE):
                continue
            assert "ARCHGATE_BIN=" not in dockerfile_path.read_text(), dockerfile_path


class TestEnsureArchgate:
    """Sandbox tests for the pinned, verified Archgate release install."""

    @pytest.mark.parametrize(
        ("os_name", "arch_name", "expected_url_fragment"),
        [
            ("Linux", "x86_64", "archgate/cli/releases/download/v0.63.0/archgate-linux-x64.tar.gz"),
            (
                "Linux",
                "aarch64",
                "r3dlex/superman/releases/download/archgate-v0.63.0-linux-arm64/archgate-linux-arm64.tar.gz",
            ),
            (
                "Darwin",
                "arm64",
                "archgate/cli/releases/download/v0.63.0/archgate-darwin-arm64.tar.gz",
            ),
        ],
    )
    def test_installs_verified_binary_and_is_idempotent(
        self,
        tmp_path: Path,
        os_name: str,
        arch_name: str,
        expected_url_fragment: str,
    ) -> None:
        env = _sandbox_env(tmp_path)
        cmd = (
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="{os_name}"; uname_m="{arch_name}"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate'
        )
        first = _run_bash(cmd, env)
        assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"

        archgate_bin = Path(env["ARCHGATE_INSTALL_PATH"])
        assert archgate_bin.is_file() and os.access(archgate_bin, os.X_OK)
        assert _sha256_bytes(archgate_bin.read_bytes()) == env["STUB_ARCHGATE_BIN_SHA256"]

        downloads = Path(env["STUB_CURL_LOG"]).read_text().splitlines()
        assert any(expected_url_fragment in url for url in downloads), downloads

        # Idempotent: a matching binary digest means no second download.
        Path(env["STUB_CURL_LOG"]).write_text("")
        second = _run_bash(cmd, env)
        assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
        assert Path(env["STUB_CURL_LOG"]).read_text() == ""

    def test_tampered_archive_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        bad = dict(env, STUB_ARCHGATE_TAR_SHA256="0" * 64)
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            bad,
        )
        assert res.returncode != 0
        assert "sha256 mismatch" in res.stdout
        assert not Path(env["ARCHGATE_INSTALL_PATH"]).exists()

    def test_tampered_linux_arm64_binary_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        # Archive digest is correct, but the recorded binary digest is not:
        # only the linux/arm64 install carries a separate binary pin.
        bad = dict(env, STUB_ARCHGATE_BIN_SHA256="f" * 64)
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="aarch64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            bad,
        )
        assert res.returncode != 0
        assert "binary sha256 mismatch" in res.stdout
        assert not Path(env["ARCHGATE_INSTALL_PATH"]).exists()

    @pytest.mark.parametrize(
        ("extra_env", "needle"),
        [
            ({"ARCHGATE_VERSION": ""}, "ARCHGATE_VERSION is empty"),
            ({"ARCHGATE_VERSION": "latest"}, "ARCHGATE_VERSION=latest is not supported"),
            ({"ARCHGATE_VERSION": "v9.9.9"}, "no pinned archive sha256 for Archgate 9.9.9"),
        ],
    )
    def test_unpinned_versions_fail_closed_before_download(
        self, tmp_path: Path, extra_env: dict[str, str], needle: str
    ) -> None:
        env = _sandbox_env(tmp_path)
        env.update(extra_env)
        res = _run_bash(
            f'source "{PROVISION}"; uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            env,
        )
        assert res.returncode != 0
        assert needle in (res.stdout + res.stderr)
        assert not Path(env["STUB_CURL_LOG"]).exists()

    def test_a_different_binary_version_is_replaced(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        install_path = Path(env["ARCHGATE_INSTALL_PATH"])
        install_path.write_text("#!/bin/sh\necho 'archgate 0.60.0'\n")
        install_path.chmod(0o755)
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="aarch64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert "replacing archgate" in res.stdout
        assert _sha256_bytes(install_path.read_bytes()) == env["STUB_ARCHGATE_BIN_SHA256"]

    def test_upstream_platform_matches_pin_by_reported_version(self, tmp_path: Path) -> None:
        """linux-x64 has no binary digest: a matching --version is kept."""
        env = _sandbox_env(tmp_path)
        install_path = Path(env["ARCHGATE_INSTALL_PATH"])
        # Simulate an installed upstream binary: same version, different bytes.
        body = f"#!/bin/sh\nprintf 'archgate version {ARCHGATE_VERSION} (upstream build)\\n'\n"
        install_path.write_text(body)
        install_path.chmod(0o755)
        res = _run_bash(
            f'source "{PROVISION}"; '
            'archgate_expected_sha256() { printf "%s" "$STUB_ARCHGATE_TAR_SHA256"; }; '
            "archgate_binary_sha256() { return 1; }; "
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert "already present" in res.stdout
        assert install_path.read_text() == body
        assert not Path(env["STUB_CURL_LOG"]).exists()

    def test_symlinked_install_dir_is_refused(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        real_target = tmp_path / "redirected-bin"
        real_target.mkdir()
        bin_dir = Path(env["ARCHGATE_INSTALL_PATH"]).parent
        for child in bin_dir.iterdir():
            child.unlink()
        bin_dir.rmdir()
        bin_dir.symlink_to(real_target)
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            env,
        )
        assert res.returncode != 0
        assert "is a symlink" in res.stdout
        assert not (real_target / "archgate").exists()

    def test_node_fallback_extracts_tar_gz_when_tar_is_absent(self, tmp_path: Path) -> None:
        """Simulates r3dlex-linux-arm64-mini-* (node and git, no tar/python3)."""
        if shutil.which("node") is None:
            pytest.skip("node not installed on test runner")
        env = _sandbox_env(
            tmp_path,
            include_tar=False,
            include_node=True,
            include_python3=False,
        )
        assert shutil.which("tar", path=env["PATH"]) is None
        assert shutil.which("python3", path=env["PATH"]) is None
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="aarch64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert (
            _sha256_bytes(Path(env["ARCHGATE_INSTALL_PATH"]).read_bytes())
            == env["STUB_ARCHGATE_BIN_SHA256"]
        )

    def test_tar_present_but_failing_falls_back_to_node(self, tmp_path: Path) -> None:
        """GNU tar without gzip (or a broken tar) must fall through to Node."""
        if shutil.which("node") is None:
            pytest.skip("node not installed on test runner")
        env = _sandbox_env(
            tmp_path,
            include_tar=True,
            include_gzip=False,
            include_node=True,
            include_python3=False,
        )
        broken_tar = Path(env["PATH"].split(os.pathsep)[0]) / "tar"
        broken_tar.write_text(
            "#!/usr/bin/env bash\n"
            "printf 'tar (child): gzip: Cannot exec: No such file or directory\\n' >&2\n"
            "exit 2\n"
        )
        broken_tar.chmod(0o755)

        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="aarch64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert (
            _sha256_bytes(Path(env["ARCHGATE_INSTALL_PATH"]).read_bytes())
            == env["STUB_ARCHGATE_BIN_SHA256"]
        )

    def test_python3_fallback_extracts_tar_gz_when_tar_fails_and_node_absent(
        self, tmp_path: Path
    ) -> None:
        if shutil.which("python3") is None:
            pytest.skip("python3 not installed on test runner")
        env = _sandbox_env(
            tmp_path,
            include_tar=True,
            include_gzip=False,
            include_node=False,
            include_python3=True,
        )
        broken_tar = Path(env["PATH"].split(os.pathsep)[0]) / "tar"
        broken_tar.write_text("#!/usr/bin/env bash\nprintf 'tar failed\\n' >&2\nexit 2\n")
        broken_tar.chmod(0o755)
        assert shutil.which("node", path=env["PATH"]) is None

        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="aarch64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert (
            _sha256_bytes(Path(env["ARCHGATE_INSTALL_PATH"]).read_bytes())
            == env["STUB_ARCHGATE_BIN_SHA256"]
        )

    @pytest.mark.parametrize("extractor", ["tar", "node", "python3"])
    def test_dot_slash_prefixed_member_extracts_across_extractors(
        self, tmp_path: Path, extractor: str
    ) -> None:
        if extractor != "tar" and shutil.which(extractor) is None:
            pytest.skip(f"{extractor} not installed on test runner")
        env = _sandbox_env(
            tmp_path,
            include_tar=(extractor == "tar"),
            include_node=(extractor == "node"),
            include_python3=(extractor == "python3"),
        )
        dot_tar, _, expected_sha = _make_archgate_tar(tmp_path, member_name="./archgate")
        out_bin = tmp_path / f"extracted-{extractor}"
        res = _run_bash(
            f'source "{PROVISION}"; extract_tar_gz_entry "{dot_tar}" "archgate" "{out_bin}"',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert _sha256_bytes(out_bin.read_bytes()) == expected_sha

    def test_all_extractors_failing_logs_tar_stderr_and_cleans_dest(self, tmp_path: Path) -> None:
        env = _sandbox_env(
            tmp_path,
            include_tar=True,
            include_node=False,
            include_python3=False,
        )
        broken_tar = Path(env["PATH"].split(os.pathsep)[0]) / "tar"
        broken_tar.write_text(
            "#!/usr/bin/env bash\nprintf 'simulated-tar-gzip-failure\\n' >&2\nexit 2\n"
        )
        broken_tar.chmod(0o755)
        dest = tmp_path / "partial-out"
        dest.write_text("partial")
        res = _run_bash(
            f'source "{PROVISION}"; '
            f'extract_tar_gz_entry "{env["STUB_ARCHGATE_TAR"]}" "archgate" "{dest}"',
            env,
        )
        assert res.returncode != 0
        assert "simulated-tar-gzip-failure" in res.stdout
        assert not dest.exists()

    def test_the_archgate_install_keeps_the_callers_cleanup(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        script = (
            'trap "echo caller-cleanup" EXIT; '
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="aarch64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_archgate'
        )
        res = _run_bash(script, env)
        assert res.returncode == 0, res.stderr
        assert "caller-cleanup" in res.stdout, "the caller's EXIT trap was swallowed"


class TestEnsureNodeLinux:
    """Sandbox tests for the pinned Node 26 provisioning."""

    def _script(self, env: dict[str, str], *pre: str) -> str:
        return (
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ' + " ".join(pre)
        )

    def test_installs_pinned_node_when_absent_and_is_idempotent(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        assert shutil.which("node", path=_job_path(env)) is None
        cmd = self._script(env, "ensure_node_linux")
        first = _run_bash(cmd, env)
        assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"

        node_bin = Path(env["NODE_INSTALL_ROOT"]) / "bin" / "node"
        assert node_bin.is_file() and os.access(node_bin, os.X_OK)
        assert subprocess.run([str(node_bin)], capture_output=True, text=True).stdout.strip() == (
            f"v{NODE_VERSION}"
        )
        downloads = Path(env["STUB_CURL_LOG"]).read_text().splitlines()
        assert any(url.endswith(f"node-v{NODE_VERSION}-linux-x64.tar.xz") for url in downloads), (
            downloads
        )

        # Second run: major 26 present on the job PATH, no re-download.
        Path(env["STUB_CURL_LOG"]).write_text("")
        second = _run_bash(cmd, env)
        assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
        assert "already on the job PATH" in second.stdout
        assert Path(env["STUB_CURL_LOG"]).read_text() == ""

    def test_a_stale_node_22_is_replaced(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        node_bin = Path(env["NODE_INSTALL_ROOT"]) / "bin" / "node"
        node_bin.parent.mkdir(parents=True, exist_ok=True)
        node_bin.write_text("#!/bin/sh\nprintf 'v22.24.0\\n'\n")
        node_bin.chmod(0o755)
        res = _run_bash(self._script(env, "ensure_node_linux"), env)
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert "replacing the node at" in res.stdout
        assert (
            subprocess.run([str(node_bin)], capture_output=True, text=True).stdout.strip()
            == f"v{NODE_VERSION}"
        )

    def test_a_stale_older_tree_under_the_install_root_is_removed(self, tmp_path: Path) -> None:
        """Archive-owned trees are replaced while third-party global packages survive."""
        env = _sandbox_env(tmp_path)
        node_root = Path(env["NODE_INSTALL_ROOT"])
        (node_root / "lib" / "node_modules" / "npm").mkdir(parents=True)
        stale_npm = node_root / "lib" / "node_modules" / "npm" / "stale-marker"
        stale_npm.write_text("stale\n")
        (node_root / "lib" / "node_modules" / "corepack").mkdir(parents=True)
        stale_corepack = node_root / "lib" / "node_modules" / "corepack" / "stale-marker"
        stale_corepack.write_text("stale\n")
        (node_root / "include" / "node").mkdir(parents=True)
        stale_header = node_root / "include" / "node" / "stale.h"
        stale_header.write_text("stale\n")
        (node_root / "lib" / "node_modules" / "operator-cli").mkdir(parents=True)
        third_party = node_root / "lib" / "node_modules" / "operator-cli" / "marker"
        third_party.write_text("keep\n")
        node_bin = node_root / "bin" / "node"
        node_bin.parent.mkdir(parents=True, exist_ok=True)
        node_bin.write_text("#!/bin/sh\nprintf 'v22.24.0\\n'\n")
        node_bin.chmod(0o755)
        res = _run_bash(self._script(env, "ensure_node_linux"), env)
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert not stale_npm.exists()
        assert not stale_corepack.exists()
        assert not stale_header.exists()
        assert third_party.read_text() == "keep\n"

    def test_corrupt_node_archive_leaves_existing_tree_untouched(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        node_root = Path(env["NODE_INSTALL_ROOT"])
        existing_npm = node_root / "lib" / "node_modules" / "npm" / "existing.js"
        existing_npm.parent.mkdir(parents=True, exist_ok=True)
        existing_npm.write_text("existing-npm\n")
        node_bin = node_root / "bin" / "node"
        node_bin.parent.mkdir(parents=True, exist_ok=True)
        node_bin.write_text("#!/bin/sh\nprintf 'v22.24.0\\n'\n")
        node_bin.chmod(0o755)

        corrupt = tmp_path / "corrupt-node.tar.xz"
        corrupt.write_bytes(b"not-a-valid-xz-archive")
        env["STUB_NODE_TAR"] = str(corrupt)
        env["STUB_NODE_TAR_SHA256"] = _sha256_bytes(corrupt.read_bytes())

        res = _run_bash(self._script(env, "ensure_node_linux"), env)
        assert res.returncode != 0
        assert "the existing tree is untouched" in res.stdout
        assert existing_npm.read_text() == "existing-npm\n"
        assert (
            subprocess.run([str(node_bin)], capture_output=True, text=True).stdout.strip()
            == "v22.24.0"
        )

    def test_older_node_earlier_on_job_path_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        shadow_dir = tmp_path / "shadow-bin"
        shadow_dir.mkdir()
        shadow_node = shadow_dir / "node"
        shadow_node.write_text("#!/bin/sh\nprintf 'v22.24.0\\n'\n")
        shadow_node.chmod(0o755)
        job_path = f"{shadow_dir}:{_job_path(env)}"
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{job_path}"; ensure_node_linux',
            env,
        )
        assert res.returncode != 0
        assert "an older Node earlier on the PATH is shadowing the pinned install" in res.stdout

    def test_tampered_node_archive_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        bad = dict(env, STUB_NODE_TAR_SHA256="0" * 64)
        assert shutil.which("node", path=_job_path(bad)) is None
        res = _run_bash(self._script(bad, "ensure_node_linux"), bad)
        assert res.returncode != 0
        assert "sha256 mismatch" in res.stdout
        assert not (Path(env["NODE_INSTALL_ROOT"]) / "bin" / "node").exists()

    @pytest.mark.parametrize(
        ("node_ver", "needle"),
        [
            ("", "NODE_VERSION is empty"),
            ("latest", "NODE_VERSION=latest is not supported"),
        ],
    )
    def test_unpinned_node_version_fails_closed_before_download(
        self, tmp_path: Path, node_ver: str, needle: str
    ) -> None:
        env = _sandbox_env(tmp_path)
        env["NODE_VERSION"] = node_ver
        res = _run_bash(self._script(env, "ensure_node_linux"), env)
        assert res.returncode != 0
        assert needle in (res.stdout + res.stderr)
        assert not Path(env["STUB_CURL_LOG"]).exists()

    def test_unknown_node_pin_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        env["NODE_VERSION"] = "26.15.2"
        # The production digest table decides here: a version without a
        # recorded pin is refused before any download.
        res = _run_bash(
            f'source "{PROVISION}"; '
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; ensure_node_linux',
            env,
        )
        assert res.returncode != 0
        assert "no pinned sha256 for Node 26.15.2" in res.stdout
        assert not Path(env["STUB_CURL_LOG"]).exists()


class TestRunnerHomesFailClosed:
    """Explicit RUNNER_HOMES entries that are not runner homes fail the run."""

    def test_missing_home_fails_before_any_download(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        env["RUNNER_HOMES"] = str(tmp_path / "no-such-runner-home")
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; '
            "main --non-interactive --doctor-prereqs-only",
            env,
        )
        assert res.returncode != 0
        assert "does not exist" in res.stdout
        assert not Path(env["STUB_CURL_LOG"]).exists()

    def test_unconfigured_home_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        unconfigured = tmp_path / "plain-dir"
        unconfigured.mkdir()
        env["RUNNER_HOMES"] = str(unconfigured)
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            'uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; '
            "main --non-interactive --doctor-prereqs-only",
            env,
        )
        assert res.returncode != 0
        assert "is not a configured runner home" in res.stdout
        assert not Path(env["STUB_CURL_LOG"]).exists()

    def test_configured_home_passes(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        res = _run_bash(
            f'source "{PROVISION}"; check_runner_homes_fail_closed && echo HOMES_OK',
            env,
        )
        assert res.returncode == 0, res.stderr
        assert "HOMES_OK" in res.stdout

    def test_unset_runner_homes_is_not_an_error(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        env.pop("RUNNER_HOMES", None)
        res = _run_bash(
            f'source "{PROVISION}"; check_runner_homes_fail_closed && echo HOMES_OK',
            env,
        )
        assert res.returncode == 0, res.stderr
        assert "HOMES_OK" in res.stdout


class TestRunnerEnvArchgateBin:
    """The runner .env gains and verifies ARCHGATE_BIN."""

    def test_env_writes_and_verifies_both_keys(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        runner_env = Path(env["RUNNER_HOMES"]) / ".env"
        res = _run_bash(
            f'source "{PROVISION}"; ensure_superman_env_in_runner; verify_runner_superman_env',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert runner_env.read_text() == (
            f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}\n"
            f"ARCHGATE_BIN={env['ARCHGATE_INSTALL_PATH']}\n"
        )

    def test_verify_fails_when_archgate_bin_is_missing_or_wrong(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        runner_env = Path(env["RUNNER_HOMES"]) / ".env"
        runner_env.write_text(f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}\n")
        runner_env.chmod(0o600)
        res = _run_bash(f'source "{PROVISION}"; verify_runner_superman_env', env)
        assert res.returncode != 0
        assert "ARCHGATE_BIN" in res.stdout

        runner_env.write_text(
            f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}\nARCHGATE_BIN=/stale/archgate\n"
        )
        res_stale = _run_bash(f'source "{PROVISION}"; verify_runner_superman_env', env)
        assert res_stale.returncode != 0

    def test_duplicate_archgate_bin_lines_are_collapsed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        runner_env = Path(env["RUNNER_HOMES"]) / ".env"
        runner_env.write_text(
            "KEEP=1\n"
            f"ARCHGATE_BIN={env['ARCHGATE_INSTALL_PATH']}\n"
            "ARCHGATE_BIN=/other/archgate\n"
            f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}\n"
        )
        runner_env.chmod(0o600)
        res = _run_bash(
            f'source "{PROVISION}"; ensure_superman_env_in_runner; verify_runner_superman_env',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert runner_env.read_text().splitlines() == [
            "KEEP=1",
            f"ARCHGATE_BIN={env['ARCHGATE_INSTALL_PATH']}",
            f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}",
        ]


class TestColimaEntrypointArchgateBin:
    """colima-entrypoint.sh syncs ARCHGATE_BIN into the persistent volume .env."""

    def test_missing_and_stale_archgate_bin_are_synced(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "container-bin"
        bin_dir.mkdir()
        shutil.copy(COLIMA_ENTRYPOINT, bin_dir / "colima-entrypoint.sh")
        (bin_dir / "colima-entrypoint.sh").chmod(0o755)
        fake_base = bin_dir / "entrypoint.sh"
        fake_base.write_text('#!/usr/bin/env bash\nprintf "ran"\n')
        fake_base.chmod(0o755)

        runner_root = tmp_path / "vol"
        runner_root.mkdir()
        env_file = runner_root / ".env"
        env_file.write_text("FOO=bar\nSUPERMAN_DENO_BIN=/usr/local/bin/deno\n")
        env_file.chmod(0o600)

        run_env = os.environ.copy()
        run_env.update(
            {
                "RUNNER_ROOT": str(runner_root),
                "SUPERMAN_DENO_BIN": "/usr/local/bin/deno",
            }
        )
        run_env.pop("ARCHGATE_BIN", None)
        res = subprocess.run(
            ["bash", str(bin_dir / "colima-entrypoint.sh")],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert env_file.read_text().splitlines() == [
            "FOO=bar",
            "SUPERMAN_DENO_BIN=/usr/local/bin/deno",
            "ARCHGATE_BIN=/usr/local/bin/archgate",
        ]
        assert (env_file.stat().st_mode & 0o777) == 0o600


class TestVerifyArchgateAndDoctorNodeCheck:
    """Direct tests for verify_archgate_runnable and check_doctor_node_major_linux."""

    def test_verify_archgate_runnable_passes_and_detects_shadowing_or_wrong_version(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        install_path = Path(env["ARCHGATE_INSTALL_PATH"])
        install_path.write_text(f"#!/bin/sh\nprintf 'archgate {ARCHGATE_VERSION}\\n'\n")
        install_path.chmod(0o755)
        ok = _run_bash(
            f'source "{PROVISION}"; DEFAULT_JOB_PATH="{_job_path(env)}"; verify_archgate_runnable',
            env,
        )
        assert ok.returncode == 0, f"stdout={ok.stdout}\nstderr={ok.stderr}"
        assert "verified: runneruser can run archgate on the default job PATH" in ok.stdout

        # A legacy binary earlier on DEFAULT_JOB_PATH fails closed.
        shadow_dir = tmp_path / "legacy-archgate-bin"
        shadow_dir.mkdir()
        (shadow_dir / "archgate").write_text("#!/bin/sh\nprintf 'archgate 0.60.0\\n'\n")
        (shadow_dir / "archgate").chmod(0o755)
        shadowed = _run_bash(
            f'source "{PROVISION}"; '
            f'DEFAULT_JOB_PATH="{shadow_dir}:{_job_path(env)}"; verify_archgate_runnable',
            env,
        )
        assert shadowed.returncode != 0
        assert "resolves archgate to" in shadowed.stdout

        # Wrong reported version at ARCHGATE_INSTALL_PATH fails closed.
        install_path.write_text("#!/bin/sh\nprintf 'archgate 0.60.0\\n'\n")
        wrong_ver = _run_bash(
            f'source "{PROVISION}"; DEFAULT_JOB_PATH="{_job_path(env)}"; verify_archgate_runnable',
            env,
        )
        assert wrong_ver.returncode != 0
        assert "unexpected output" in wrong_ver.stdout

    def test_check_doctor_node_major_linux_verifies_v26_and_warns_on_mismatch(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        node_bin = Path(env["NODE_INSTALL_ROOT"]) / "bin" / "node"
        node_bin.parent.mkdir(parents=True, exist_ok=True)
        node_bin.write_text(f"#!/bin/sh\nprintf 'v{NODE_VERSION}\\n'\n")
        node_bin.chmod(0o755)

        ok = _run_bash(
            f'source "{PROVISION}"; uname_s="Linux"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; check_doctor_node_major_linux',
            env,
        )
        assert ok.returncode == 0
        assert "verified: node v26.15.1 on the default job PATH matches major 26" in ok.stdout

        node_bin.write_text("#!/bin/sh\nprintf 'v22.24.0\\n'\n")
        mismatch = _run_bash(
            f'source "{PROVISION}"; uname_s="Linux"; '
            f'DEFAULT_JOB_PATH="{_job_path(env)}"; check_doctor_node_major_linux',
            env,
        )
        assert mismatch.returncode == 0
        assert "WARN: node at" in mismatch.stdout
        assert "reports major 22 (superman doctor expects major 26" in mismatch.stdout
