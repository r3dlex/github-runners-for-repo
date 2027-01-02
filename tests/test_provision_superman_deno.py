"""Sandbox and contract tests for pinned Deno (SUPERMAN_DENO_BIN) and superman provisioning."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "github_runners_for_repo" / "scripts" / "provision-host.sh"
COLIMA_DOCKERFILE = ROOT / "scripts" / "colima-ci" / "Dockerfile"
COLIMA_SUPERMAN_LAUNCHER = ROOT / "scripts" / "colima-ci" / "superman-launcher.sh"
COLIMA_ENTRYPOINT = ROOT / "scripts" / "colima-ci" / "colima-entrypoint.sh"
BASE_ENTRYPOINT = ROOT / "scripts" / "colima-ci" / "entrypoint.sh"
SHARED_CI_ENTRYPOINT = ROOT / "scripts" / "ci-images" / "shared" / "entrypoint.sh"

# Exact reviewed .superman/ci/tool-assets.json Deno 2.9.9 trust anchors.
DENO_VERSION = "2.9.9"
TOOL_ASSETS_DENO = {
    "darwin-arm64": {
        "target": "aarch64-apple-darwin",
        "sha256": "09a92f9c78ae8f6215631156dd5585f038aa81f9e20d185d6f8a7dcfe925e17f",
        "binarySha256": "ae2721a7c8ab143131475fe3c28f36ac8b8a0fc0570821cb441e39e2f9e7f98d",
    },
    "linux-x64": {
        "target": "x86_64-unknown-linux-gnu",
        "sha256": "96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909",
        "binarySha256": "db2a5857522380eb5181819a52be76d0d2dec03145873e0da95a322bf9ebd730",
    },
    "linux-arm64": {
        "target": "aarch64-unknown-linux-gnu",
        "sha256": "038787cef2029b4c8260abfea17bbfd7b7af2d62e023d4d629d0006848c36df1",
        "binarySha256": "f09244447cc8b457198f4979fd1533b7ad6d65816ac5260aecbe8d1d508e12a5",
    },
}
PINNED_SUPERMAN_COMMIT = "190605f296d63b7042e2d35393643e226c45730c"
PINNED_SUPERMAN_SOURCE_SHA256 = "1bdad423fb38ae300b2c7e9fe3f0825fc71efe4c58837e283322cd913a909c7c"

REQUIRED_BINARIES = (
    "bash",
    "cat",
    "chmod",
    "dirname",
    "env",
    "grep",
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
  *denoland/deno/releases/download/*)
    cat "$STUB_DENO_ZIP" > "$out"
    ;;
  *archgate*)
    cat "$STUB_ARCHGATE_TAR" > "$out"
    ;;
  */archive/*.tar.gz)
    cat "$STUB_SUPERMAN_TAR" > "$out"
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
  set -- root 0 0 "${STUB_ROOT_GROUP:-root}"
elif [ -n "${target:-}" ]; then
  set -- "$target" 1001 1001 "$target"
else
  set -- "${STUB_INVOKING_USER:-runneruser}" "${STUB_INVOKING_UID:-1001}" 1001 runneruser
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
      "${STUB_ROOT_LIB_PARENT_DIR:-}" | "${STUB_ROOT_LIB_PARENT_DIR_REAL:-}")
        printf '%s\\n' "${STUB_ROOT_LIB_PARENT_OWNER:-${STUB_PROTECTED_DIR_OWNER:-root}}"
        exit 0
        ;;
      "${STUB_ROOT_BIN_DIR:-}" | "${STUB_ROOT_BIN_DIR_REAL:-}" | \\
      "${STUB_ROOT_LIB_DIR:-}" | "${STUB_ROOT_LIB_DIR_REAL:-}")
        printf '%s\\n' "${STUB_PROTECTED_DIR_OWNER:-root}"
        exit 0
        ;;
      *actions-runner*/.env)
        printf '%s\\n' "${STUB_ENV_FILE_OWNER:-${STUB_RUNNER_OWNER:-runneruser}}"
        exit 0
        ;;
      *actions-runner*)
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


def _make_deno_zip(tmp_path: Path, version: str = DENO_VERSION) -> tuple[Path, str, str]:
    deno_script = (
        "#!/bin/sh\n"
        'if [ "${1:-}" = "--version" ]; then\n'
        f'  printf "deno {version} (stable, release)\\nv8 13.0\\ntypescript 5.7\\n"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "run" ]; then\n'
        "  shift\n"
        '  while [ "$#" -gt 0 ]; do\n'
        '    case "$1" in --*) shift ;; *) break ;; esac\n'
        "  done\n"
        '  entry="$1"; shift\n'
        '  exec /bin/sh "$entry" "$@"\n'
        "fi\n"
        "exit 1\n"
    ).encode()
    bin_sha = _sha256_bytes(deno_script)
    zip_path = tmp_path / "deno-fixture.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("deno", deno_script)
    return zip_path, _sha256_bytes(zip_path.read_bytes()), bin_sha


def _make_superman_tar(tmp_path: Path, commit: str = PINNED_SUPERMAN_COMMIT) -> tuple[Path, str]:
    src_root = tmp_path / "src-build" / f"superman-{commit}"
    (src_root / "src").mkdir(parents=True)
    main_ts = src_root / "src" / "main.ts"
    # Executed by the fake deno binary above during sandbox tests so we can
    # inspect the exact scrubbed environment and CLI argv.
    main_ts.write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" = "--version" ]; then\n'
        '  printf "superman 0.1.1\\n"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "--dump-env" ]; then\n'
        "  env\n"
        '  printf "ARGS:%s\\n" "$*"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    main_ts.chmod(0o755)
    tar_path = tmp_path / f"superman-{commit}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(src_root, arcname=src_root.name)
    return tar_path, _sha256_bytes(tar_path.read_bytes())


def _make_archgate_tar(tmp_path: Path, version: str = "0.63.0") -> tuple[Path, str, str]:
    """A fake reviewed Archgate release archive with one `archgate` member."""
    archgate_script = (
        f'#!/bin/sh\nprintf "archgate {version} (superman-reviewed)\\n"\nexit 0\n'
    ).encode()
    tar_path = tmp_path / "archgate-fixture.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        info = tarfile.TarInfo("archgate")
        info.size = len(archgate_script)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(archgate_script))
    return tar_path, _sha256_bytes(tar_path.read_bytes()), _sha256_bytes(archgate_script)


def _sandbox_env(
    tmp_path: Path,
    *,
    include_curl: bool = True,
    include_unzip: bool = True,
    include_node: bool = False,
    include_python3: bool = False,
) -> dict[str, str]:
    stub_dir = tmp_path / "stubs"
    sysbin = tmp_path / "sysbin"
    stub_dir.mkdir(exist_ok=True)
    sysbin.mkdir(exist_ok=True)

    host_path = os.environ.get("PATH", "")
    for name in REQUIRED_BINARIES:
        target = shutil.which(name, path=host_path)
        assert target is not None, f"missing required host binary {name}"
        link = sysbin / name
        if not link.exists():
            link.symlink_to(target)
    for name in SHA256_BINARIES:
        target = shutil.which(name, path=host_path)
        if target and not (sysbin / name).exists():
            (sysbin / name).symlink_to(target)
    if include_unzip and shutil.which("unzip", path=host_path):
        (sysbin / "unzip").symlink_to(shutil.which("unzip", path=host_path))
    if include_node and shutil.which("node", path=host_path):
        (sysbin / "node").symlink_to(shutil.which("node", path=host_path))
    if include_python3 and shutil.which("python3", path=host_path):
        (sysbin / "python3").symlink_to(shutil.which("python3", path=host_path))

    stubs: list[tuple[str, str]] = [("chown", CHOWN_STUB), ("id", ID_STUB)]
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
    root_lib_parent = tmp_path / "usr-local-lib"
    root_lib_parent.mkdir(exist_ok=True, mode=0o755)
    root_lib = root_lib_parent / "superman"
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    runner_home = home / "actions-runner"
    runner_home.mkdir(exist_ok=True)
    (runner_home / ".path").write_text(f"{root_bin}:/usr/bin:/bin\n")

    deno_zip, deno_zip_sha, deno_bin_sha = _make_deno_zip(tmp_path)
    sup_tar, sup_tar_sha = _make_superman_tar(tmp_path)
    ag_tar, ag_tar_sha, ag_bin_sha = _make_archgate_tar(tmp_path)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{stub_dir}{os.pathsep}{sysbin}",
            "HOME": str(home),
            "PROVISION_SUDO": "env",
            "DENO_INSTALL_PATH": str(root_bin / "deno"),
            "ARCHGATE_INSTALL_PATH": str(root_bin / "archgate"),
            "SUPERMAN_INSTALL_PATH": str(root_bin / "superman"),
            "SUPERMAN_INSTALL_ROOT": str(root_lib),
            "RUNNER_HOMES": str(runner_home),
            "RUNNER_HOME_PARENTS": "",
            "STUB_CURL_LOG": str(tmp_path / "curl.log"),
            "STUB_CHOWN_LOG": str(tmp_path / "chown.log"),
            "STUB_DENO_ZIP": str(deno_zip),
            "STUB_DENO_ZIP_SHA256": deno_zip_sha,
            "STUB_DENO_BIN_SHA256": deno_bin_sha,
            "STUB_SUPERMAN_TAR": str(sup_tar),
            "STUB_SUPERMAN_TAR_SHA256": sup_tar_sha,
            "STUB_ARCHGATE_TAR": str(ag_tar),
            "STUB_ARCHGATE_TAR_SHA256": ag_tar_sha,
            "STUB_ARCHGATE_BIN_SHA256": ag_bin_sha,
            "STUB_ROOT_BIN_DIR": str(root_bin),
            "STUB_ROOT_BIN_DIR_REAL": str(root_bin.resolve()),
            "STUB_ROOT_LIB_PARENT_DIR": str(root_lib_parent),
            "STUB_ROOT_LIB_PARENT_DIR_REAL": str(root_lib_parent.resolve()),
            "STUB_ROOT_LIB_DIR": str(root_lib),
            "STUB_ROOT_LIB_DIR_REAL": str(root_lib.resolve()),
            "STUB_RUNNER_OWNER": "runneruser",
            "STUB_INVOKING_USER": "runneruser",
            "STUB_INVOKING_UID": "1001",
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
        'deno_expected_sha256() { printf "%s" "$STUB_DENO_ZIP_SHA256"; }; '
        'deno_binary_sha256() { printf "%s" "$STUB_DENO_BIN_SHA256"; }; '
        'superman_recorded_source_sha256() { printf "%s" "$STUB_SUPERMAN_TAR_SHA256"; }; '
        'archgate_expected_sha256() { printf "%s" "$STUB_ARCHGATE_TAR_SHA256"; }; '
        'archgate_binary_sha256() { printf "%s" "$STUB_ARCHGATE_BIN_SHA256"; }; '
    )


class TestPinnedToolAssetsParity:
    """Recorded Deno and Superman pins match .superman/ci/tool-assets.json and colima-ci."""

    @pytest.mark.parametrize(
        ("platform", "meta"),
        list(TOOL_ASSETS_DENO.items()),
    )
    def test_provision_host_deno_digests_match_tool_assets_json(
        self, tmp_path: Path, platform: str, meta: dict[str, str]
    ) -> None:
        env = _sandbox_env(tmp_path)
        res = _run_bash(
            f'source "{PROVISION}"; '
            f'printf "%s %s %s" '
            f'"$(deno_target "{platform}")" '
            f'"$(deno_expected_sha256 "{DENO_VERSION}" "{platform}")" '
            f'"$(deno_binary_sha256 "{DENO_VERSION}" "{platform}")"',
            env,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout == f"{meta['target']} {meta['sha256']} {meta['binarySha256']}"

    def test_colima_x64_dockerfile_matches_pinned_deno_superman_and_forbids_app_key(
        self,
    ) -> None:
        dockerfile = COLIMA_DOCKERFILE.read_text()
        x64 = TOOL_ASSETS_DENO["linux-x64"]
        assert f"ARG DENO_VERSION={DENO_VERSION}" in dockerfile
        assert f"ARG DENO_SHA256={x64['sha256']}" in dockerfile
        assert f"ARG DENO_BINARY_SHA256={x64['binarySha256']}" in dockerfile
        assert f"ARG SUPERMAN_COMMIT={PINNED_SUPERMAN_COMMIT}" in dockerfile
        assert f"ARG SUPERMAN_SOURCE_SHA256={PINNED_SUPERMAN_SOURCE_SHA256}" in dockerfile
        assert "SUPERMAN_DENO_BIN=/usr/local/bin/deno" in dockerfile
        assert "ARCHGATE_BIN=/usr/local/bin/archgate" in dockerfile
        assert 'test -x "$ARCHGATE_BIN"' in dockerfile
        assert "ARG TSRS_SHA256=" in dockerfile
        assert "ARG TSRS_LINUX_X64_SHA256=" in dockerfile
        assert "npm install" not in dockerfile
        assert "RUNNER_ALLOW_RUNASROOT=" not in dockerfile
        assert not re.search(r"^[ \t]*ENV\b[^\n]*SUPERMAN_APP_KEY_PATH=", dockerfile, re.MULTILINE)
        assert not re.search(r"^[ \t]*ARG\b[^\n]*SUPERMAN_APP_KEY_PATH", dockerfile, re.MULTILINE)
        assert re.search(r"^USER runner$", dockerfile, re.MULTILINE)
        for cmd in (
            "--no-same-owner",
            "test ! -w /usr/local/bin",
            "test ! -w /usr/local/lib",
            "test ! -w /usr/local/bin/deno",
            "test ! -w /usr/local/bin/superman",
            "COPY superman-launcher.sh /usr/local/bin/superman",
            "COPY colima-entrypoint.sh /usr/local/bin/colima-entrypoint.sh",
            'ENTRYPOINT ["/usr/local/bin/colima-entrypoint.sh"]',
            "command -v deno",
            "command -v superman",
            "command -v pnpm",
            "command -v biome",
            "command -v tsrs",
            "command -v trivy",
            "command -v archgate",
            "tsrs --version",
            'python3 -c "import jsonschema"',
            "superman --version",
        ):
            assert cmd in dockerfile
        assert BASE_ENTRYPOINT.read_bytes() == SHARED_CI_ENTRYPOINT.read_bytes()

        # Verify every logical instruction line starts with a valid Dockerfile keyword
        # (catches accidental uncontinued multi-line shell blocks).
        valid_instructions = {
            "FROM",
            "ARG",
            "ENV",
            "SHELL",
            "RUN",
            "COPY",
            "USER",
            "WORKDIR",
            "ENTRYPOINT",
        }
        continued = False
        for raw_line in dockerfile.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not continued:
                keyword = stripped.split(None, 1)[0]
                assert keyword in valid_instructions, (
                    f"invalid Dockerfile instruction line: {raw_line!r}"
                )
            continued = stripped.endswith("\\")

    def test_colima_superman_launcher_matches_rendered_launcher_byte_for_byte(
        self, tmp_path: Path
    ) -> None:
        assert COLIMA_SUPERMAN_LAUNCHER.is_file()
        env = _sandbox_env(tmp_path)
        rendered = _run_bash(
            f'source "{PROVISION}"; '
            'render_superman_launcher "/usr/local/lib/superman/current/src/main.ts" "/usr/local/bin/deno"',
            env,
        )
        assert rendered.returncode == 0, rendered.stderr
        assert COLIMA_SUPERMAN_LAUNCHER.read_text() == rendered.stdout


class TestEnsureDenoAndSuperman:
    """Sandbox tests for checksum-locked Deno, superman launcher, and runner .env."""

    @pytest.mark.parametrize(
        ("os_name", "arch_name", "expected_target"),
        [
            ("Linux", "aarch64", "aarch64-unknown-linux-gnu"),
            ("Linux", "x86_64", "x86_64-unknown-linux-gnu"),
            ("Darwin", "arm64", "aarch64-apple-darwin"),
        ],
    )
    def test_doctor_prereqs_only_installs_verifies_and_is_idempotent(
        self,
        tmp_path: Path,
        os_name: str,
        arch_name: str,
        expected_target: str,
    ) -> None:
        env = _sandbox_env(tmp_path)
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"
        cmd = (
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="{os_name}"; uname_m="{arch_name}"; '
            f'DEFAULT_JOB_PATH="{job_path}"; '
            "main --non-interactive --doctor-prereqs-only"
        )
        first = _run_bash(cmd, env)
        assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"

        deno_bin = Path(env["DENO_INSTALL_PATH"])
        archgate_bin = Path(env["ARCHGATE_INSTALL_PATH"])
        superman_bin = Path(env["SUPERMAN_INSTALL_PATH"])
        runner_env = Path(env["RUNNER_HOMES"]) / ".env"

        assert deno_bin.is_file() and os.access(deno_bin, os.X_OK)
        assert archgate_bin.is_file() and os.access(archgate_bin, os.X_OK)
        assert superman_bin.is_file() and os.access(superman_bin, os.X_OK)
        assert runner_env.read_text() == (
            f"SUPERMAN_DENO_BIN={deno_bin}\nARCHGATE_BIN={archgate_bin}\n"
        )

        downloads = Path(env["STUB_CURL_LOG"]).read_text().splitlines()
        assert any(url.endswith(f"v{DENO_VERSION}/deno-{expected_target}.zip") for url in downloads)
        assert any(url.endswith(f"/archive/{PINNED_SUPERMAN_COMMIT}.tar.gz") for url in downloads)
        assert any("archgate" in url and url.endswith(".tar.gz") for url in downloads)

        # Second run must not re-download any archive and must not duplicate .env lines.
        Path(env["STUB_CURL_LOG"]).write_text("")
        second = _run_bash(cmd, env)
        assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
        assert Path(env["STUB_CURL_LOG"]).read_text() == ""
        assert runner_env.read_text() == (
            f"SUPERMAN_DENO_BIN={deno_bin}\nARCHGATE_BIN={archgate_bin}\n"
        )

    def test_node_fallback_extracts_deno_zip_when_unzip_and_python_are_absent(
        self, tmp_path: Path
    ) -> None:
        """Simulates r3dlex-linux-arm64-mini-2 (ships node and git, no python3 or unzip)."""
        if shutil.which("node") is None:
            pytest.skip("node not installed on test runner")
        env = _sandbox_env(
            tmp_path,
            include_unzip=False,
            include_node=True,
            include_python3=False,
        )
        assert shutil.which("unzip", path=env["PATH"]) is None
        assert shutil.which("python3", path=env["PATH"]) is None
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="aarch64"; DEFAULT_JOB_PATH="{job_path}"; '
            "ensure_deno",
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert (
            _sha256_bytes(Path(env["DENO_INSTALL_PATH"]).read_bytes())
            == env["STUB_DENO_BIN_SHA256"]
        )

    @pytest.mark.parametrize(
        ("extra_env", "fn_call", "needle"),
        [
            ({"DENO_VERSION": "latest"}, "ensure_deno", "DENO_VERSION=latest is not supported"),
            ({"DENO_VERSION": "v9.9.9"}, "ensure_deno", "no pinned sha256 for Deno 9.9.9"),
            (
                {"SUPERMAN_COMMIT": "latest"},
                "ensure_superman",
                "40-character lowercase hex commit SHA",
            ),
            (
                {"SUPERMAN_COMMIT": "main"},
                "ensure_superman",
                "40-character lowercase hex commit SHA",
            ),
            (
                {"SUPERMAN_COMMIT": "a" * 40},
                "ensure_superman",
                "no pinned sha256 for Superman commit",
            ),
            (
                {
                    "SUPERMAN_COMMIT": PINNED_SUPERMAN_COMMIT,
                    "SUPERMAN_SOURCE_SHA256": "b" * 64,
                },
                "ensure_superman",
                "disagrees with the recorded sha256",
            ),
        ],
    )
    def test_unpinned_or_conflicting_versions_fail_closed_before_download(
        self,
        tmp_path: Path,
        extra_env: dict[str, str],
        fn_call: str,
        needle: str,
    ) -> None:
        env = _sandbox_env(tmp_path)
        env.update(extra_env)
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"
        res = _run_bash(
            f'source "{PROVISION}"; uname_s="Linux"; uname_m="x86_64"; '
            f'DEFAULT_JOB_PATH="{job_path}"; {fn_call}',
            env,
        )
        assert res.returncode != 0
        assert needle in (res.stdout + res.stderr)
        assert not Path(env["STUB_CURL_LOG"]).exists()

    def test_tampered_archive_or_binary_checksum_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"

        # Archive sha256 mismatch
        bad_zip_env = dict(env, STUB_DENO_ZIP_SHA256="0" * 64)
        res_zip = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; DEFAULT_JOB_PATH="{job_path}"; ensure_deno',
            bad_zip_env,
        )
        assert res_zip.returncode != 0
        assert "sha256 mismatch" in res_zip.stdout
        assert not Path(env["DENO_INSTALL_PATH"]).exists()

        # Extracted binary sha256 mismatch
        bad_bin_env = dict(env, STUB_DENO_BIN_SHA256="f" * 64)
        res_bin = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; DEFAULT_JOB_PATH="{job_path}"; ensure_deno',
            bad_bin_env,
        )
        assert res_bin.returncode != 0
        assert "binary sha256 mismatch" in res_bin.stdout
        assert not Path(env["DENO_INSTALL_PATH"]).exists()

    def test_unprotected_install_dir_is_refused(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        env["STUB_PROTECTED_DIR_OWNER"] = "runneruser"
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; DEFAULT_JOB_PATH="{job_path}"; ensure_deno',
            env,
        )
        assert res.returncode != 0
        assert "not owned by root" in res.stdout
        assert not Path(env["DENO_INSTALL_PATH"]).exists()

    def test_superman_launcher_neutralizes_env_and_preserves_allowlist_and_args(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"
        setup = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; DEFAULT_JOB_PATH="{job_path}"; '
            "ensure_deno; ensure_superman",
            env,
        )
        assert setup.returncode == 0, setup.stderr

        run_env = dict(
            env,
            DENO_V8_FLAGS="--expose-gc",
            NODE_OPTIONS="--inspect",
            LD_PRELOAD="/tmp/evil.so",
            DENORT_BIN="/tmp/evil-denort",
            UNLISTED_SECRET="top-secret-do-not-pass",
            HEAD_REF="feat/with spaces & $specials",
            ARCHGATE_TELEMETRY="0",
            SUPERMAN_DENO_BIN=env["DENO_INSTALL_PATH"],
        )
        dump = subprocess.run(
            [env["SUPERMAN_INSTALL_PATH"], "--dump-env", "arg one", "arg two"],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert dump.returncode == 0, dump.stderr
        lines = dump.stdout.splitlines()
        assert "DENO_NO_UPDATE_CHECK=1" in lines
        assert "DENO_NO_PACKAGE_JSON=1" in lines
        assert "DENO_NO_PROMPT=1" in lines
        assert "ARCHGATE_TELEMETRY=0" in lines
        assert f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}" in lines
        assert "HEAD_REF=feat/with spaces & $specials" in lines
        assert "ARGS:--dump-env arg one arg two" in lines
        for forbidden in (
            "DENO_V8_FLAGS=",
            "NODE_OPTIONS=",
            "LD_PRELOAD=",
            "DENORT_BIN=",
            "UNLISTED_SECRET=",
        ):
            assert not any(line.startswith(forbidden) for line in lines), lines

        # When SUPERMAN_DENO_BIN is unset in caller env, launcher still runs
        # via DEFAULT_DENO_BIN but does NOT fabricate SUPERMAN_DENO_BIN in env.
        run_env_no_deno_var = dict(run_env)
        run_env_no_deno_var.pop("SUPERMAN_DENO_BIN", None)
        dump_unset = subprocess.run(
            [env["SUPERMAN_INSTALL_PATH"], "--dump-env"],
            env=run_env_no_deno_var,
            capture_output=True,
            text=True,
            check=False,
        )
        assert dump_unset.returncode == 0, dump_unset.stderr
        assert not any(
            line.startswith("SUPERMAN_DENO_BIN=") for line in dump_unset.stdout.splitlines()
        )

    def test_runner_env_preserves_other_keys_scrubs_app_key_value_free_and_refuses_symlinks(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        secret_key_path = "/private/do-not-leak-app-key.pem"
        env["SUPERMAN_APP_KEY_PATH"] = secret_key_path
        runner_home = Path(env["RUNNER_HOMES"])
        env_file = runner_home / ".env"
        # Include leading whitespace, `export` with tabs/multiple spaces, and spaces before `=`.
        env_file.write_text(
            "LANG=C.UTF-8\n"
            f"  export \t SUPERMAN_APP_KEY_PATH  = {secret_key_path}\n"
            "  export   SUPERMAN_DENO_BIN = /old/deno\n"
            "  export   ARCHGATE_BIN = /old/archgate\n"
            "CUSTOM_FLAG=1\n"
        )
        env_file.chmod(0o600)

        res = _run_bash(
            f'source "{PROVISION}"; ensure_superman_env_in_runner; verify_runner_superman_env',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        combined_output = res.stdout + res.stderr
        assert secret_key_path not in combined_output
        assert "removing SUPERMAN_APP_KEY_PATH" in combined_output
        assert (env_file.stat().st_mode & 0o777) == 0o600

        written = env_file.read_text().splitlines()
        assert written == [
            "LANG=C.UTF-8",
            f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}",
            f"ARCHGATE_BIN={env['ARCHGATE_INSTALL_PATH']}",
            "CUSTOM_FLAG=1",
        ]

        # Symlinked .env must fail closed without overwriting target.
        outside = tmp_path / "outside-target"
        outside.write_text("KEEP=1\n")
        env_file.unlink()
        env_file.symlink_to(outside)
        res_sym = _run_bash(
            f'source "{PROVISION}"; ensure_superman_env_in_runner',
            env,
        )
        assert res_sym.returncode != 0
        assert "refusing to follow symlinked runner env file" in res_sym.stdout
        assert outside.read_text() == "KEEP=1\n"

    def test_node_fetch_and_zlib_fallback_without_curl_unzip_or_python(
        self, tmp_path: Path
    ) -> None:
        """Exercises both download_https_file Node fetch and extract_zip_entry Node zlib."""
        if shutil.which("node") is None:
            pytest.skip("node not installed on test runner")
        env = _sandbox_env(
            tmp_path,
            include_curl=False,
            include_unzip=False,
            include_node=True,
            include_python3=False,
        )
        assert shutil.which("curl", path=env["PATH"]) is None
        assert shutil.which("unzip", path=env["PATH"]) is None
        assert shutil.which("python3", path=env["PATH"]) is None

        preload = tmp_path / "mock-fetch.cjs"
        preload.write_text(
            'const fs = require("node:fs");\n'
            "globalThis.fetch = async (url) => ({\n"
            "  ok: true,\n"
            "  status: 200,\n"
            "  arrayBuffer: async () => {\n"
            "    const s = String(url);\n"
            '    const src = s.includes("archgate") ? process.env.STUB_ARCHGATE_TAR\n'
            '      : s.endsWith(".zip") ? process.env.STUB_DENO_ZIP\n'
            "      : process.env.STUB_SUPERMAN_TAR;\n"
            "    const b = fs.readFileSync(src);\n"
            "    return b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength);\n"
            "  },\n"
            "});\n"
        )
        env["NODE_OPTIONS"] = f"--require {preload}"
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"
        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="aarch64"; DEFAULT_JOB_PATH="{job_path}"; '
            "ensure_deno; ensure_superman; ensure_archgate",
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert Path(env["DENO_INSTALL_PATH"]).is_file()
        assert Path(env["SUPERMAN_INSTALL_PATH"]).is_file()
        assert Path(env["ARCHGATE_INSTALL_PATH"]).is_file()

    def test_symlinked_install_dir_and_unprotected_superman_parent_fail_closed(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        job_path = f"{Path(env['DENO_INSTALL_PATH']).parent}:/usr/bin:/bin"

        # Non-root parent of SUPERMAN_INSTALL_ROOT must be refused.
        bad_parent_env = dict(env, STUB_ROOT_LIB_PARENT_OWNER="runneruser")
        res_parent = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; DEFAULT_JOB_PATH="{job_path}"; '
            "ensure_superman",
            bad_parent_env,
        )
        assert res_parent.returncode != 0
        assert "not owned by root" in res_parent.stdout

        # Symlinked install directory must be refused before staging.
        real_target = tmp_path / "redirected-bin"
        real_target.mkdir()
        bin_dir = Path(env["DENO_INSTALL_PATH"]).parent
        if bin_dir.exists():
            shutil.rmtree(bin_dir)
        bin_dir.symlink_to(real_target)
        res_sym = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; DEFAULT_JOB_PATH="{job_path}"; '
            "ensure_deno",
            env,
        )
        assert res_sym.returncode != 0
        assert "is a symlink" in res_sym.stdout
        assert not (real_target / "deno").exists()

    def test_root_owned_runner_home_fallback_and_multiple_runner_homes(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path)
        home = Path(env["HOME"])
        runner_a = home / "actions-runner-1"
        runner_b = home / "actions-runner-2"
        runner_a.mkdir()
        runner_b.mkdir()
        bin_parent = Path(env["DENO_INSTALL_PATH"]).parent
        (runner_a / ".path").write_text(f"{bin_parent}:/usr/bin:/bin\n")
        (runner_b / ".path").write_text(f"{bin_parent}:/usr/bin:/bin\n")
        env["RUNNER_HOMES"] = f"{runner_a} {runner_b}"
        # Make runner homes appear root-owned so verify_* takes the checked=0 world-executable branch.
        env["STUB_RUNNER_OWNER"] = "root"
        env["STUB_INVOKING_USER"] = "root"
        env["STUB_INVOKING_UID"] = "0"
        job_path = f"{bin_parent}:/usr/bin:/bin"

        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'uname_s="Linux"; uname_m="x86_64"; DEFAULT_JOB_PATH="{job_path}"; '
            "main --non-interactive --doctor-prereqs-only",
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert "executable by every user on this host" in res.stdout
        for rdir in (runner_a, runner_b):
            env_file = rdir / ".env"
            assert env_file.read_text() == (
                f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}\n"
                f"ARCHGATE_BIN={env['ARCHGATE_INSTALL_PATH']}\n"
            )
            assert (env_file.stat().st_mode & 0o777) == 0o600

    def test_colima_entrypoint_scrubs_reused_volume_env_and_unsets_app_key(
        self, tmp_path: Path
    ) -> None:
        assert COLIMA_ENTRYPOINT.is_file()
        bin_dir = tmp_path / "container-bin"
        bin_dir.mkdir()
        shutil.copy(COLIMA_ENTRYPOINT, bin_dir / "colima-entrypoint.sh")
        (bin_dir / "colima-entrypoint.sh").chmod(0o755)
        fake_base = bin_dir / "entrypoint.sh"
        fake_base.write_text(
            "#!/usr/bin/env bash\n"
            'printf "APP_KEY=%s\\n" "${SUPERMAN_APP_KEY_PATH-UNSET}" > "$RUNNER_ROOT/observed"\n'
            'printf "ARGS=%s\\n" "$*" >> "$RUNNER_ROOT/observed"\n'
        )
        fake_base.chmod(0o755)

        runner_root = tmp_path / "vol"
        runner_root.mkdir()
        env_file = runner_root / ".env"
        secret_val = "/do/not/leak/colima-key.pem"
        env_file.write_text(
            "FOO=bar\n"
            f"  export\tSUPERMAN_APP_KEY_PATH = {secret_val}\n"
            "SUPERMAN_DENO_BIN = /stale/deno\n"
            "ARCHGATE_BIN = /stale/archgate\n"
        )
        env_file.chmod(0o600)

        run_env = os.environ.copy()
        run_env.update(
            {
                "RUNNER_ROOT": str(runner_root),
                "SUPERMAN_DENO_BIN": "/usr/local/bin/deno",
                "ARCHGATE_BIN": "/usr/local/bin/archgate",
                "SUPERMAN_APP_KEY_PATH": secret_val,
            }
        )
        res = subprocess.run(
            ["bash", str(bin_dir / "colima-entrypoint.sh")],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert secret_val not in (res.stdout + res.stderr)
        assert "removing SUPERMAN_APP_KEY_PATH" in res.stderr
        assert (env_file.stat().st_mode & 0o777) == 0o600
        assert env_file.read_text().splitlines() == [
            "FOO=bar",
            "SUPERMAN_DENO_BIN=/usr/local/bin/deno",
            "ARCHGATE_BIN=/usr/local/bin/archgate",
        ]
        assert (runner_root / "observed").read_text() == "APP_KEY=UNSET\nARGS=\n"

        # Symlinked .env in persistent volume must fail closed before entrypoint.sh runs.
        outside = tmp_path / "outside-env"
        outside.write_text("KEEP=1\n")
        env_file.unlink()
        env_file.symlink_to(outside)
        (runner_root / "observed").unlink()
        res_sym = subprocess.run(
            ["bash", str(bin_dir / "colima-entrypoint.sh")],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_sym.returncode != 0
        assert "refusing to follow symlinked runner .env" in res_sym.stderr
        assert not (runner_root / "observed").exists()

    def test_cross_user_invocation_and_wrong_owner_env_file_repair(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        stub_dir = Path(env["PATH"].split(os.pathsep, 1)[0])
        sudo_log = tmp_path / "sudo.log"
        sudo_stub = stub_dir / "sudo"
        sudo_stub.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "sudo %s\\n" "$*" >> "{sudo_log}"\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in\n'
            "    -n|-E|-H) shift ;;\n"
            "    -u) shift 2 ;;\n"
            "    --) shift; break ;;\n"
            "    *) break ;;\n"
            "  esac\n"
            "done\n"
            'exec "$@"\n'
        )
        sudo_stub.chmod(0o755)

        runner_home = Path(env["RUNNER_HOMES"])
        env_file = runner_home / ".env"
        env_file.write_text(f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}\n")
        env_file.chmod(0o600)

        # Simulate operator != runneruser escalating via sudo with a wrong-owner (root) .env.
        env["PROVISION_SUDO"] = "sudo"
        env["STUB_INVOKING_USER"] = "operator"
        env["STUB_INVOKING_UID"] = "1002"
        env["STUB_RUNNER_OWNER"] = "runneruser"
        env["STUB_ENV_FILE_OWNER"] = "root"

        # verify_runner_superman_env alone must reject a root-owned .env in a runneruser home.
        bad_verify = _run_bash(
            f'source "{PROVISION}"; verify_runner_superman_env',
            env,
        )
        assert bad_verify.returncode != 0
        assert "owned by root, expected runner home owner runneruser" in bad_verify.stdout

        # Make chown update STUB_ENV_FILE_OWNER state via file marker, or assert chown called
        # and then verify passes once ownership matches runneruser.
        fix_res = _run_bash(
            f'source "{PROVISION}"; ensure_superman_env_in_runner',
            env,
        )
        assert fix_res.returncode == 0, f"stdout={fix_res.stdout}\nstderr={fix_res.stderr}"
        chown_calls = Path(env["STUB_CHOWN_LOG"]).read_text()
        assert f"chown runneruser:runneruser {env_file}" in chown_calls
        assert "-u runneruser" in sudo_log.read_text()

        env["STUB_ENV_FILE_OWNER"] = "runneruser"
        ok_verify = _run_bash(
            f'source "{PROVISION}"; verify_runner_superman_env',
            env,
        )
        assert ok_verify.returncode == 0, f"stdout={ok_verify.stdout}\nstderr={ok_verify.stderr}"
