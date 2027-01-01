"""Sandbox and contract tests for pinned Deno (SUPERMAN_DENO_BIN) and superman provisioning."""

from __future__ import annotations

import hashlib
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
PINNED_SUPERMAN_COMMIT = "6505e6b9400bc2c8fa5f8edb4c7deb2f7650a846"
PINNED_SUPERMAN_SOURCE_SHA256 = "57cb3bf97b03ce843630b30798d4eaa4860644a05f384ed71e08aa6d05259b3f"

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
      "${STUB_ROOT_BIN_DIR:-}" | "${STUB_ROOT_BIN_DIR_REAL:-}" | \\
      "${STUB_ROOT_LIB_DIR:-}" | "${STUB_ROOT_LIB_DIR_REAL:-}")
        printf '%s\\n' "${STUB_PROTECTED_DIR_OWNER:-root}"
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


def _sandbox_env(
    tmp_path: Path,
    *,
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

    for name, content in (
        ("curl", CURL_STUB),
        ("chown", CHOWN_STUB),
        ("id", ID_STUB),
    ):
        p = stub_dir / name
        p.write_text(content)
        p.chmod(0o755)

    real_stat = shutil.which("stat", path=host_path)
    assert real_stat is not None
    stat_p = stub_dir / "stat"
    stat_p.write_text(STAT_STUB.replace("{real_stat}", real_stat))
    stat_p.chmod(0o755)

    root_bin = tmp_path / "usr-local-bin"
    root_lib = tmp_path / "usr-local-lib-superman"
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    runner_home = home / "actions-runner"
    runner_home.mkdir(exist_ok=True)
    (runner_home / ".path").write_text(f"{root_bin}:/usr/bin:/bin\n")

    deno_zip, deno_zip_sha, deno_bin_sha = _make_deno_zip(tmp_path)
    sup_tar, sup_tar_sha = _make_superman_tar(tmp_path)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{stub_dir}{os.pathsep}{sysbin}",
            "HOME": str(home),
            "PROVISION_SUDO": "env",
            "DENO_INSTALL_PATH": str(root_bin / "deno"),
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
            "STUB_ROOT_BIN_DIR": str(root_bin),
            "STUB_ROOT_BIN_DIR_REAL": str(root_bin.resolve()),
            "STUB_ROOT_LIB_DIR": str(root_lib),
            "STUB_ROOT_LIB_DIR_REAL": str(root_lib.resolve()),
            "STUB_RUNNER_OWNER": "runneruser",
            "STUB_INVOKING_USER": "runneruser",
            "STUB_INVOKING_UID": "1001",
        }
    )
    env.pop("SUPERMAN_APP_KEY_PATH", None)
    env.pop("SUPERMAN_DENO_BIN", None)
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
        assert "RUNNER_ALLOW_RUNASROOT=" not in dockerfile
        assert not re.search(r"^[ \t]*ENV\b[^\n]*SUPERMAN_APP_KEY_PATH=", dockerfile, re.MULTILINE)
        assert not re.search(r"^[ \t]*ARG\b[^\n]*SUPERMAN_APP_KEY_PATH", dockerfile, re.MULTILINE)
        assert re.search(r"^USER runner$", dockerfile, re.MULTILINE)
        for cmd in (
            "COPY superman-launcher.sh /usr/local/bin/superman",
            "command -v deno",
            "command -v superman",
            "command -v pnpm",
            "command -v biome",
            "command -v tsrs",
            "command -v trivy",
            "command -v archgate",
            'python3 -c "import jsonschema"',
            "superman --version",
        ):
            assert cmd in dockerfile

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
        superman_bin = Path(env["SUPERMAN_INSTALL_PATH"])
        runner_env = Path(env["RUNNER_HOMES"]) / ".env"

        assert deno_bin.is_file() and os.access(deno_bin, os.X_OK)
        assert superman_bin.is_file() and os.access(superman_bin, os.X_OK)
        assert runner_env.read_text() == f"SUPERMAN_DENO_BIN={deno_bin}\n"

        downloads = Path(env["STUB_CURL_LOG"]).read_text().splitlines()
        assert any(url.endswith(f"v{DENO_VERSION}/deno-{expected_target}.zip") for url in downloads)
        assert any(url.endswith(f"/archive/{PINNED_SUPERMAN_COMMIT}.tar.gz") for url in downloads)

        # Second run must not re-download either archive and must not duplicate .env lines.
        Path(env["STUB_CURL_LOG"]).write_text("")
        second = _run_bash(cmd, env)
        assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
        assert Path(env["STUB_CURL_LOG"]).read_text() == ""
        assert runner_env.read_text() == f"SUPERMAN_DENO_BIN={deno_bin}\n"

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
        env_file.write_text(
            f"LANG=C.UTF-8\nSUPERMAN_APP_KEY_PATH={secret_key_path}\n"
            "SUPERMAN_DENO_BIN=/old/deno\nCUSTOM_FLAG=1\n"
        )

        res = _run_bash(
            f'source "{PROVISION}"; ensure_superman_env_in_runner; verify_runner_superman_env',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        combined_output = res.stdout + res.stderr
        assert secret_key_path not in combined_output
        assert "removing SUPERMAN_APP_KEY_PATH" in combined_output

        written = env_file.read_text().splitlines()
        assert written == [
            "LANG=C.UTF-8",
            f"SUPERMAN_DENO_BIN={env['DENO_INSTALL_PATH']}",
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
