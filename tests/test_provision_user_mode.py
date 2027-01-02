"""Sandbox tests for macOS no-sudo --user-mode provisioning and stdin piping in provision-host.sh."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "github_runners_for_repo" / "scripts" / "provision-host.sh"

DENO_VERSION = "2.9.9"
ARCHGATE_VERSION = "0.63.0"
PINNED_SUPERMAN_COMMIT = "190605f296d63b7042e2d35393643e226c45730c"

DARWIN_DENO_ARCHIVE_SHA256 = "09a92f9c78ae8f6215631156dd5585f038aa81f9e20d185d6f8a7dcfe925e17f"
DARWIN_DENO_BINARY_SHA256 = "ae2721a7c8ab143131475fe3c28f36ac8b8a0fc0570821cb441e39e2f9e7f98d"
DARWIN_ARCHGATE_ARCHIVE_SHA256 = "96df56739d237ef80952ea6702d926e2b5462cb98708d7c7689b7057046d1310"
PINNED_SUPERMAN_SOURCE_SHA256 = "1bdad423fb38ae300b2c7e9fe3f0825fc71efe4c58837e283322cd913a909c7c"

REQUIRED_BINARIES = (
    "bash",
    "cat",
    "chmod",
    "cut",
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
)
SHA256_BINARIES = ("sha256sum", "shasum")

UNAME_STUB = """#!/usr/bin/env bash
case "${1:-}" in
  -s) printf '%s\\n' "${STUB_UNAME_S:-Darwin}" ;;
  -m) printf '%s\\n' "${STUB_UNAME_M:-arm64}" ;;
  *) printf '%s %s\\n' "${STUB_UNAME_S:-Darwin}" "${STUB_UNAME_M:-arm64}" ;;
esac
"""

SUDO_TRAP_STUB = """#!/usr/bin/env bash
printf 'sudo %s\\n' "$*" >> "$STUB_SUDO_LOG"
printf 'ERROR: sudo must never be called in --user-mode (%s)\\n' "$*" >&2
exit 99
"""

CHOWN_STUB = """#!/usr/bin/env bash
printf 'chown %s\\n' "$*" >> "$STUB_CHOWN_LOG"
exit 0
"""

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
  set -- root 0 0 "${STUB_ROOT_GROUP:-wheel}"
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
    if [ -n "${STUB_BINARY_OWNER_TARGET:-}" ] && [ "$target" = "$STUB_BINARY_OWNER_TARGET" ]; then
      printf '%s\\n' "${STUB_BINARY_OWNER:-root}"
      exit 0
    fi
    if [ -n "${STUB_DIR_OWNER_TARGET:-}" ] && {
      [ "$target" = "$STUB_DIR_OWNER_TARGET" ] ||
      [ "$target" = "${STUB_DIR_OWNER_TARGET_REAL:-}" ];
    }; then
      printf '%s\\n' "${STUB_DIR_OWNER:-root}"
      exit 0
    fi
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
      "${STUB_TMP_ROOT:-}"/* | "${STUB_TMP_ROOT_REAL:-}"/*)
        printf '%s\\n' "${STUB_DEFAULT_OWNER:-${STUB_INVOKING_USER:-runneruser}}"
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
    main_ts.write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" = "--version" ]; then\n'
        '  printf "superman 0.1.1\\n"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    main_ts.chmod(0o755)
    tar_path = tmp_path / f"superman-{commit}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(src_root, arcname=src_root.name)
    return tar_path, _sha256_bytes(tar_path.read_bytes())


def _make_archgate_tar(tmp_path: Path, version: str = ARCHGATE_VERSION) -> tuple[Path, str, str]:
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


def _bash_interpreters() -> list[str]:
    """Distinct bash binaries on this host (includes /bin/bash 3.2 on macOS)."""
    seen: set[Path] = set()
    interpreters: list[str] = []
    candidates: list[str] = []
    if Path("/bin/bash").is_file() and os.access("/bin/bash", os.X_OK):
        candidates.append("/bin/bash")
    if path_bash := shutil.which("bash"):
        candidates.append(path_bash)
    for cand in candidates:
        resolved = Path(cand).resolve()
        if resolved not in seen:
            seen.add(resolved)
            interpreters.append(cand)
    return interpreters or ["bash"]


BASH_INTERPRETERS = _bash_interpreters()


def _sandbox_env(
    tmp_path: Path,
    *,
    create_homebrew: bool = True,
    homebrew_mode: int = 0o775,
    bash_bin: str | None = None,
) -> dict[str, str]:
    stub_dir = tmp_path / "stubs"
    sysbin = tmp_path / "sysbin"
    stub_dir.mkdir(parents=True, exist_ok=True)
    sysbin.mkdir(parents=True, exist_ok=True)

    host_path = os.environ.get("PATH", "")
    for name in REQUIRED_BINARIES:
        if name == "bash" and bash_bin is not None:
            target: str | None = (
                bash_bin if os.path.isabs(bash_bin) else shutil.which(bash_bin, path=host_path)
            )
        else:
            target = shutil.which(name, path=host_path)
        assert target is not None, f"missing required host binary {name}"
        link = sysbin / name
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(target)
    for name in SHA256_BINARIES:
        target = shutil.which(name, path=host_path)
        if target and not (sysbin / name).exists():
            (sysbin / name).symlink_to(target)
    if (unzip_bin := shutil.which("unzip", path=host_path)) and not (sysbin / "unzip").exists():
        (sysbin / "unzip").symlink_to(unzip_bin)
    if (node_bin := shutil.which("node", path=host_path)) and not (sysbin / "node").exists():
        (sysbin / "node").symlink_to(node_bin)
    if (py_bin := shutil.which("python3", path=host_path)) and not (sysbin / "python3").exists():
        (sysbin / "python3").symlink_to(py_bin)

    for name, content in (
        ("uname", UNAME_STUB),
        ("sudo", SUDO_TRAP_STUB),
        ("chown", CHOWN_STUB),
        ("curl", CURL_STUB),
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

    hb_prefix = tmp_path / "opt-homebrew"
    if create_homebrew:
        (hb_prefix / "bin").mkdir(parents=True, exist_ok=True)
        (hb_prefix / "lib").mkdir(parents=True, exist_ok=True)
        hb_prefix.chmod(0o755)
        (hb_prefix / "bin").chmod(homebrew_mode)
        (hb_prefix / "lib").chmod(homebrew_mode)

    root_bin = tmp_path / "usr-local-bin"
    root_lib_parent = tmp_path / "usr-local-lib"
    root_lib_parent.mkdir(exist_ok=True)
    root_lib_parent.chmod(0o755)
    root_lib = root_lib_parent / "superman"

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    runner_1 = home / "actions-runner-1"
    runner_2 = home / "actions-runner-2"
    runner_1.mkdir(exist_ok=True)
    runner_2.mkdir(exist_ok=True)
    (runner_1 / ".path").write_text("/usr/local/bin:/usr/bin:/bin\n")
    (runner_2 / ".path").write_text("/usr/local/bin:/usr/bin:/bin\n")

    deno_zip, deno_zip_sha, deno_bin_sha = _make_deno_zip(tmp_path)
    sup_tar, sup_tar_sha = _make_superman_tar(tmp_path)
    ag_tar, ag_tar_sha, ag_bin_sha = _make_archgate_tar(tmp_path)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{stub_dir}{os.pathsep}{sysbin}",
            "HOME": str(home),
            "USER_MODE_HOMEBREW_PREFIX": str(hb_prefix),
            "RUNNER_HOMES": f"{runner_1} {runner_2}",
            "RUNNER_HOME_PARENTS": "",
            "STUB_TMP_ROOT": str(tmp_path),
            "STUB_TMP_ROOT_REAL": str(tmp_path.resolve()),
            "STUB_UNAME_S": "Darwin",
            "STUB_UNAME_M": "arm64",
            "STUB_CURL_LOG": str(tmp_path / "curl.log"),
            "STUB_CHOWN_LOG": str(tmp_path / "chown.log"),
            "STUB_SUDO_LOG": str(tmp_path / "sudo.log"),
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
    for key in (
        "DENO_INSTALL_PATH",
        "ARCHGATE_INSTALL_PATH",
        "SUPERMAN_INSTALL_PATH",
        "SUPERMAN_INSTALL_ROOT",
        "SUPERMAN_APP_KEY_PATH",
        "SUPERMAN_DENO_BIN",
        "ARCHGATE_BIN",
        "PROVISION_SUDO",
        "USER_MODE",
    ):
        env.pop(key, None)
    return env


def _run_bash(
    script: str,
    env: dict[str, str],
    *,
    bash_bin: str = "bash",
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash_bin, "-c", script],
        env=env,
        cwd=str(cwd) if cwd is not None else None,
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
        "archgate_binary_sha256() { return 1; }; "
    )


class TestFlagParsingAndPlatformGuards:
    """Flag parsing, usage output, opt-in isolation, and macOS/non-root guards."""

    def test_help_documents_user_mode_flag(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        res = subprocess.run(
            ["bash", str(PROVISION), "--help"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert "--user-mode" in res.stdout
        assert "--doctor-prereqs-only" in res.stdout
        assert "--non-interactive" in res.stdout

    def test_parse_args_sets_flags_and_ignores_ambient_user_mode_env(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        # Ambient USER_MODE=1 in environment must NOT activate user mode without --user-mode.
        env["USER_MODE"] = "1"
        default_res = _run_bash(
            f'source "{PROVISION}"; parse_args --doctor-prereqs-only; '
            'printf "USER_MODE=%s DOCTOR=%s NON_INT=%s" '
            '"$USER_MODE" "$DOCTOR_PREREQS_ONLY" "$NON_INTERACTIVE"',
            env,
        )
        assert default_res.returncode == 0, default_res.stderr
        assert default_res.stdout == "USER_MODE=0 DOCTOR=1 NON_INT=0"

        user_res = _run_bash(
            f'source "{PROVISION}"; '
            "parse_args --user-mode --doctor-prereqs-only --non-interactive; "
            'printf "USER_MODE=%s DOCTOR=%s NON_INT=%s" '
            '"$USER_MODE" "$DOCTOR_PREREQS_ONLY" "$NON_INTERACTIVE"',
            env,
        )
        assert user_res.returncode == 0, user_res.stderr
        assert user_res.stdout == "USER_MODE=1 DOCTOR=1 NON_INT=1"

    def test_unknown_flag_fails_closed(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        res = subprocess.run(
            ["bash", str(PROVISION), "--bogus-flag"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0
        assert "unknown argument '--bogus-flag'" in res.stdout

    @pytest.mark.parametrize("os_name", ["Linux", "FreeBSD"])
    def test_user_mode_is_refused_outside_darwin_before_any_download(
        self, tmp_path: Path, os_name: str
    ) -> None:
        env = _sandbox_env(tmp_path)
        env["STUB_UNAME_S"] = os_name
        env["STUB_UNAME_M"] = "x86_64"
        res = subprocess.run(
            ["bash", str(PROVISION), "--user-mode", "--doctor-prereqs-only"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0
        assert "--user-mode is only supported on macOS (Darwin)" in res.stdout
        assert not Path(env["STUB_CURL_LOG"]).exists()
        assert not Path(env["STUB_SUDO_LOG"]).exists()

    def test_user_mode_is_refused_when_running_as_root(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        env["STUB_INVOKING_USER"] = "root"
        env["STUB_INVOKING_UID"] = "0"
        res = subprocess.run(
            ["bash", str(PROVISION), "--user-mode", "--doctor-prereqs-only"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0
        assert "--user-mode must run as a non-root user" in res.stdout
        assert not Path(env["STUB_CURL_LOG"]).exists()


class TestUserModePrefixSelection:
    """Prefix selection chooses writable user-owned /opt/homebrew/bin else ~/.local/bin."""

    def test_selects_homebrew_prefix_when_writable_and_user_owned(self, tmp_path: Path) -> None:
        # 0o775 matches standard Apple silicon Homebrew (/opt/homebrew/bin drwxrwxr-x).
        env = _sandbox_env(tmp_path, create_homebrew=True, homebrew_mode=0o775)
        hb_prefix = Path(env["USER_MODE_HOMEBREW_PREFIX"])
        res = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            'printf "%s|%s|%s|%s" '
            '"$DENO_INSTALL_PATH" "$ARCHGATE_INSTALL_PATH" '
            '"$SUPERMAN_INSTALL_PATH" "$SUPERMAN_INSTALL_ROOT"',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        parts = res.stdout.splitlines()[-1].split("|")
        assert parts == [
            str(hb_prefix / "bin" / "deno"),
            str(hb_prefix / "bin" / "archgate"),
            str(hb_prefix / "bin" / "superman"),
            str(hb_prefix / "lib" / "superman"),
        ]

    def test_falls_back_to_dot_local_when_homebrew_absent(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path, create_homebrew=False)
        home = Path(env["HOME"])
        res = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            'printf "%s|%s|%s|%s" '
            '"$DENO_INSTALL_PATH" "$ARCHGATE_INSTALL_PATH" '
            '"$SUPERMAN_INSTALL_PATH" "$SUPERMAN_INSTALL_ROOT"',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        parts = res.stdout.splitlines()[-1].split("|")
        assert parts == [
            str(home / ".local" / "bin" / "deno"),
            str(home / ".local" / "bin" / "archgate"),
            str(home / ".local" / "bin" / "superman"),
            str(home / ".local" / "lib" / "superman"),
        ]

    def test_falls_back_to_dot_local_when_homebrew_not_writable_or_wrong_owner(
        self, tmp_path: Path
    ) -> None:
        # Case 1: /opt/homebrew/bin owned by root / another admin user.
        env_owner = _sandbox_env(tmp_path / "case-owner", create_homebrew=True)
        hb_bin = Path(env_owner["USER_MODE_HOMEBREW_PREFIX"]) / "bin"
        env_owner["STUB_DIR_OWNER_TARGET"] = str(hb_bin)
        env_owner["STUB_DIR_OWNER_TARGET_REAL"] = str(hb_bin.resolve())
        env_owner["STUB_DIR_OWNER"] = "root"
        res_owner = _run_bash(
            f'source "{PROVISION}"; select_user_mode_prefix',
            env_owner,
        )
        assert res_owner.returncode == 0, res_owner.stderr
        assert res_owner.stdout == str(Path(env_owner["HOME"]) / ".local")

        # Case 2: /opt/homebrew/bin not writable by current user (0o555).
        if os.geteuid() != 0:
            env_ro = _sandbox_env(tmp_path / "case-ro", create_homebrew=True, homebrew_mode=0o555)
            try:
                res_ro = _run_bash(
                    f'source "{PROVISION}"; select_user_mode_prefix',
                    env_ro,
                )
                assert res_ro.returncode == 0, res_ro.stderr
                assert res_ro.stdout == str(Path(env_ro["HOME"]) / ".local")
            finally:
                hb_ro = Path(env_ro["USER_MODE_HOMEBREW_PREFIX"])
                (hb_ro / "bin").chmod(0o755)
                (hb_ro / "lib").chmod(0o755)

        # Case 3: /opt/homebrew/bin world-writable (0o777) is rejected and falls back.
        env_ww = _sandbox_env(tmp_path / "case-ww", create_homebrew=True, homebrew_mode=0o777)
        res_ww = _run_bash(
            f'source "{PROVISION}"; select_user_mode_prefix',
            env_ww,
        )
        assert res_ww.returncode == 0, res_ww.stderr
        assert res_ww.stdout == str(Path(env_ww["HOME"]) / ".local")


class TestUserModeInstallEnvAndDoctorVerification:
    """End-to-end --user-mode installs, .env updates, .path updates, and doctor checks."""

    @pytest.mark.parametrize("use_homebrew", [True, False])
    def test_user_mode_doctor_prereqs_end_to_end_and_idempotent_without_sudo(
        self, tmp_path: Path, use_homebrew: bool
    ) -> None:
        env = _sandbox_env(tmp_path, create_homebrew=use_homebrew)
        hb_prefix = Path(env["USER_MODE_HOMEBREW_PREFIX"])
        home = Path(env["HOME"])
        expected_prefix = hb_prefix if use_homebrew else (home / ".local")
        expected_bin = expected_prefix / "bin"

        runner_1, runner_2 = (Path(p) for p in env["RUNNER_HOMES"].split())
        secret_val = "/private/do-not-print-app-key.pem"
        (runner_1 / ".env").write_text(f"KEEP_VAR=1\nexport SUPERMAN_APP_KEY_PATH={secret_val}\n")
        (runner_1 / ".env").chmod(0o640)
        # Put /usr/local/bin ahead of expected_bin in runner_2/.path with a stale superman
        # in usr-local-bin to verify user-mode promotes expected_bin ahead of stale binaries.
        stale_dir = tmp_path / "stale-usr-local-bin"
        stale_dir.mkdir()
        stale_sup = stale_dir / "superman"
        stale_sup.write_text("#!/bin/sh\nexit 1\n")
        stale_sup.chmod(0o755)
        (runner_2 / ".path").write_text(f"{stale_dir}:/usr/bin:{expected_bin}\n")

        cmd = f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only'
        first = _run_bash(cmd, env)
        assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"
        assert secret_val not in (first.stdout + first.stderr)
        assert not Path(env["STUB_SUDO_LOG"]).exists(), "sudo must never run in --user-mode"
        assert not Path(env["STUB_CHOWN_LOG"]).exists(), "chown must never run in --user-mode"

        deno_bin = expected_bin / "deno"
        archgate_bin = expected_bin / "archgate"
        superman_bin = expected_bin / "superman"
        superman_tree = expected_prefix / "lib" / "superman" / f"superman-{PINNED_SUPERMAN_COMMIT}"

        assert deno_bin.is_file() and os.access(deno_bin, os.X_OK)
        assert archgate_bin.is_file() and os.access(archgate_bin, os.X_OK)
        assert superman_bin.is_file() and os.access(superman_bin, os.X_OK)
        assert (superman_tree / "src" / "main.ts").is_file()

        # Verify .env contents and preserved permissions across both runner homes.
        assert (runner_1 / ".env").read_text().splitlines() == [
            "KEEP_VAR=1",
            f"SUPERMAN_DENO_BIN={deno_bin}",
            f"ARCHGATE_BIN={archgate_bin}",
        ]
        assert ((runner_1 / ".env").stat().st_mode & 0o777) == 0o640
        assert (runner_2 / ".env").read_text().splitlines() == [
            f"SUPERMAN_DENO_BIN={deno_bin}",
            f"ARCHGATE_BIN={archgate_bin}",
        ]
        assert ((runner_2 / ".env").stat().st_mode & 0o777) == 0o600

        # Verify .path puts expected_bin at the front (ahead of stale_dir) without duplicates.
        for rdir in (runner_1, runner_2):
            entries = (rdir / ".path").read_text().strip().split(":")
            assert entries[0] == str(expected_bin), entries
            assert entries.count(str(expected_bin)) == 1, entries

        # Second run is idempotent: zero re-downloads and unchanged .env / .path.
        Path(env["STUB_CURL_LOG"]).write_text("")
        path_2_before = (runner_2 / ".path").read_text()
        second = _run_bash(cmd, env)
        assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
        assert Path(env["STUB_CURL_LOG"]).read_text() == ""
        assert (runner_2 / ".path").read_text() == path_2_before
        assert not Path(env["STUB_SUDO_LOG"]).exists()

    def test_user_mode_keeps_strict_version_and_checksum_verification(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path, create_homebrew=True)
        hb_bin = Path(env["USER_MODE_HOMEBREW_PREFIX"]) / "bin"

        # Mutable version (latest) must still fail closed before download.
        latest_env = dict(env, DENO_VERSION="latest")
        res_latest = _run_bash(
            f'source "{PROVISION}"; main --user-mode --doctor-prereqs-only',
            latest_env,
        )
        assert res_latest.returncode != 0
        assert "DENO_VERSION=latest is not supported" in (res_latest.stdout + res_latest.stderr)
        assert not Path(env["STUB_CURL_LOG"]).exists()

        # Tampered checksum must fail closed without installing binary.
        bad_sha_env = dict(env, STUB_DENO_BIN_SHA256="0" * 64)
        res_bad = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            bad_sha_env,
        )
        assert res_bad.returncode != 0
        assert "binary sha256 mismatch" in res_bad.stdout
        assert not (hb_bin / "deno").exists()

    def test_user_mode_verifies_binaries_when_no_runner_homes_exist(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path, create_homebrew=False)
        for p in env["RUNNER_HOMES"].split():
            shutil.rmtree(p)
        env["RUNNER_HOMES"] = ""

        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert "verified: runneruser can run deno" in res.stdout
        assert "verified: runneruser can run superman" in res.stdout
        assert "verified: runneruser can run archgate" in res.stdout

    def test_doctor_verification_rejects_root_or_foreign_owned_binary_in_user_mode(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path, create_homebrew=True)
        hb_bin = Path(env["USER_MODE_HOMEBREW_PREFIX"]) / "bin"
        setup = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            env,
        )
        assert setup.returncode == 0, setup.stderr

        # Simulate deno binary owned by root instead of the runner/current user.
        bad_owner_env = dict(
            env,
            STUB_BINARY_OWNER_TARGET=str(hb_bin / "deno"),
            STUB_BINARY_OWNER="root",
        )
        res_owner = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            "verify_deno_runnable",
            bad_owner_env,
        )
        assert res_owner.returncode != 0
        assert "owned by 'root', expected runner user or current user" in res_owner.stdout

        # Simulate world-writable binary (0o777).
        (hb_bin / "deno").chmod(0o777)
        res_ww = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            "verify_deno_runnable",
            env,
        )
        assert res_ww.returncode != 0
        assert "world-writable" in res_ww.stdout

    def test_user_mode_refuses_foreign_runner_home_or_foreign_env_file_without_sudo(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path, create_homebrew=True)
        foreign_env = dict(env, STUB_RUNNER_OWNER="otheruser")
        res_home = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            foreign_env,
        )
        assert res_home.returncode != 0
        assert "--user-mode runs without sudo as runneruser" in res_home.stdout
        assert not Path(env["STUB_SUDO_LOG"]).exists()

        runner_1 = Path(env["RUNNER_HOMES"].split()[0])
        (runner_1 / ".env").write_text("FOO=1\n")
        bad_env_owner = dict(env, STUB_ENV_FILE_OWNER="root")
        res_env = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            bad_env_owner,
        )
        assert res_env.returncode != 0
        assert "--user-mode runs without sudo and cannot chown it" in res_env.stdout
        assert not Path(env["STUB_SUDO_LOG"]).exists()


class TestDefaultModeKeepsRootOwnedUsrLocalContract:
    """Without --user-mode, macOS default mode still enforces root-owned /usr/local."""

    def test_default_mode_on_darwin_keeps_usr_local_paths_and_rejects_user_owned_dir(
        self, tmp_path: Path
    ) -> None:
        env = _sandbox_env(tmp_path, create_homebrew=True)
        # Verify default paths remain /usr/local/... even when /opt/homebrew/bin is writable.
        paths_res = _run_bash(
            f'source "{PROVISION}"; parse_args --doctor-prereqs-only; configure_user_mode; '
            'printf "%s|%s|%s|%s" '
            '"$DENO_INSTALL_PATH" "$ARCHGATE_INSTALL_PATH" '
            '"$SUPERMAN_INSTALL_PATH" "$SUPERMAN_INSTALL_ROOT"',
            env,
        )
        assert paths_res.returncode == 0, paths_res.stderr
        assert paths_res.stdout == (
            "/usr/local/bin/deno|/usr/local/bin/archgate|"
            "/usr/local/bin/superman|/usr/local/lib/superman"
        )

        # Point default mode at a user-owned (non-root) 0755 directory: must be REFUSED
        # on ownership even under hosts whose ambient umask is 0002.
        root_bin = Path(env["STUB_ROOT_BIN_DIR"])
        root_bin.mkdir(parents=True, exist_ok=True)
        root_bin.chmod(0o755)
        default_env = dict(
            env,
            PROVISION_SUDO="env",
            DENO_INSTALL_PATH=str(root_bin / "deno"),
            ARCHGATE_INSTALL_PATH=str(root_bin / "archgate"),
            SUPERMAN_INSTALL_PATH=str(root_bin / "superman"),
            SUPERMAN_INSTALL_ROOT=env["STUB_ROOT_LIB_DIR"],
            STUB_PROTECTED_DIR_OWNER="runneruser",
        )
        job_path = f"{root_bin}:/usr/bin:/bin"
        refused = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'DEFAULT_JOB_PATH="{job_path}"; '
            "main --non-interactive --doctor-prereqs-only",
            default_env,
        )
        assert refused.returncode != 0
        assert "not owned by root" in refused.stdout
        assert not (root_bin / "deno").exists()

        # Group-writable (0o775) root-owned directory must ALSO still be refused in default mode.
        root_bin.chmod(0o775)
        group_writable_env = dict(default_env, STUB_PROTECTED_DIR_OWNER="root")
        refused_gw = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'DEFAULT_JOB_PATH="{job_path}"; '
            "main --non-interactive --doctor-prereqs-only",
            group_writable_env,
        )
        assert refused_gw.returncode != 0
        assert "is group writable" in refused_gw.stdout
        assert not (root_bin / "deno").exists()

        # Root-owned 0o755 directory succeeds in default mode and chowns to root.
        root_bin.chmod(0o755)
        accepted = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}'
            f'DEFAULT_JOB_PATH="{job_path}"; '
            "main --non-interactive --doctor-prereqs-only",
            group_writable_env,
        )
        assert accepted.returncode == 0, f"stdout={accepted.stdout}\nstderr={accepted.stderr}"
        assert (root_bin / "deno").is_file()
        assert "chown root:" in Path(env["STUB_CHOWN_LOG"]).read_text()


class TestPipedToBashStdinExecution:
    """Piping provision-host.sh to `bash -s -- ...` works under `set -u` while sourcing stays inert."""

    def test_piping_provision_host_with_help_succeeds_under_set_u(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        script_text = PROVISION.read_text()
        res = subprocess.run(
            ["bash", "-s", "--", "--help"],
            input=script_text,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert "BASH_SOURCE" not in res.stderr
        assert "unbound variable" not in res.stderr
        assert "--user-mode" in res.stdout

    def test_piping_unmodified_script_executes_user_mode_end_to_end(self, tmp_path: Path) -> None:
        """Proves piped stdin (`BASH_SOURCE` unset, `$0 == bash`) actually runs `main "$@"`."""
        env = _sandbox_env(tmp_path, create_homebrew=True)
        stub_dir = Path(env["PATH"].split(os.pathsep, 1)[0])
        sysbin = Path(env["PATH"].split(os.pathsep, 1)[1])
        real_sha = shutil.which("sha256sum", path=str(sysbin)) or shutil.which(
            "shasum", path=str(sysbin)
        )
        assert real_sha is not None
        real_cmd = (
            f'"{real_sha}" "$1"' if real_sha.endswith("sha256sum") else f'"{real_sha}" -a 256 "$1"'
        )

        # Map the three offline fixture archives + fake deno binary to the recorded darwin-arm64
        # digests so the 100% unmodified script bytes can run end-to-end over stdin offline.
        sha_stub = stub_dir / "sha256sum"
        sha_stub.write_text(
            "#!/usr/bin/env bash\n"
            "out=$(" + real_cmd + ")\n"
            'actual="${out%% *}"\n'
            'case "$actual" in\n'
            f'  "{env["STUB_DENO_ZIP_SHA256"]}") printf "%s  %s\\n" "{DARWIN_DENO_ARCHIVE_SHA256}" "$1" ;;\n'
            f'  "{env["STUB_DENO_BIN_SHA256"]}") printf "%s  %s\\n" "{DARWIN_DENO_BINARY_SHA256}" "$1" ;;\n'
            f'  "{env["STUB_ARCHGATE_TAR_SHA256"]}") printf "%s  %s\\n" "{DARWIN_ARCHGATE_ARCHIVE_SHA256}" "$1" ;;\n'
            f'  "{env["STUB_SUPERMAN_TAR_SHA256"]}") printf "%s  %s\\n" "{PINNED_SUPERMAN_SOURCE_SHA256}" "$1" ;;\n'
            '  *) printf "%s\\n" "$out" ;;\n'
            "esac\n"
        )
        sha_stub.chmod(0o755)

        res = subprocess.run(
            ["bash", "-s", "--", "--user-mode", "--doctor-prereqs-only"],
            input=PROVISION.read_text(),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert "unbound variable" not in res.stderr
        assert "doctor prerequisites provisioning complete" in res.stdout

        hb_bin = Path(env["USER_MODE_HOMEBREW_PREFIX"]) / "bin"
        assert (hb_bin / "deno").is_file()
        assert (hb_bin / "archgate").is_file()
        assert (hb_bin / "superman").is_file()
        runner_1 = Path(env["RUNNER_HOMES"].split()[0])
        assert (runner_1 / ".env").read_text() == (
            f"SUPERMAN_DENO_BIN={hb_bin / 'deno'}\nARCHGATE_BIN={hb_bin / 'archgate'}\n"
        )
        assert not Path(env["STUB_SUDO_LOG"]).exists()

    def test_sourcing_provision_host_still_does_not_run_main(self, tmp_path: Path) -> None:
        env = _sandbox_env(tmp_path)
        res = _run_bash(
            f'source "{PROVISION}" --bogus-arg-ignored-when-sourced; '
            'declare -F main >/dev/null && printf "SOURCED_OK"',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.stdout == "SOURCED_OK"
        assert not Path(env["STUB_CURL_LOG"]).exists()


class TestReviewRegressionEdgeCases:
    """Regression coverage for PR #123 review findings (including macOS /bin/bash 3.2)."""

    @pytest.mark.parametrize("bash_bin", BASH_INTERPRETERS)
    def test_path_promotion_when_all_bin_dirs_already_present(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        """Finding #1: empty `missing=()` during USER_MODE_BIN_DIR promotion on Bash 3.2 `set -u`."""
        env = _sandbox_env(tmp_path, create_homebrew=True, bash_bin=bash_bin)
        hb_bin = Path(env["USER_MODE_HOMEBREW_PREFIX"]) / "bin"
        home = Path(env["HOME"]).resolve()
        runner_1 = Path(env["RUNNER_HOMES"].split()[0])
        env["RUNNER_HOMES"] = str(runner_1)

        # Every bin_dirs entry (including real /opt/homebrew/bin if present on host) is already
        # in .path, so missing=() is empty while hb_bin is NOT at position 0.
        all_entries = [
            "/usr/local/bin",
            str(home / ".local" / "bin"),
            str(home / ".bun" / "bin"),
        ]
        if Path("/opt/homebrew/bin").is_dir():
            all_entries.append("/opt/homebrew/bin")
        all_entries.extend(["/usr/bin", "/bin", str(hb_bin)])
        (runner_1 / ".path").write_text(":".join(all_entries) + "\n")

        cmd = f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only'
        first = _run_bash(cmd, env, bash_bin=bash_bin)
        assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"
        assert f"(promoted {hb_bin})" in first.stdout

        updated_entries = (runner_1 / ".path").read_text().strip().split(":")
        assert updated_entries[0] == str(hb_bin), updated_entries
        assert updated_entries.count(str(hb_bin)) == 1, updated_entries

        second = _run_bash(cmd, env, bash_bin=bash_bin)
        assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
        assert f"updated {runner_1 / '.path'}" not in second.stdout
        assert (runner_1 / ".path").read_text().strip().split(":") == updated_entries

    @pytest.mark.parametrize("bash_bin", BASH_INTERPRETERS)
    @pytest.mark.parametrize("use_homebrew", [True, False])
    def test_user_mode_bin_already_first_is_not_demoted_when_other_bin_dirs_missing(
        self, tmp_path: Path, bash_bin: str, use_homebrew: bool
    ) -> None:
        """Finding #2: USER_MODE_BIN_DIR at index 0 must stay at index 0 when missing != ()."""
        env = _sandbox_env(tmp_path, create_homebrew=use_homebrew, bash_bin=bash_bin)
        hb_prefix = Path(env["USER_MODE_HOMEBREW_PREFIX"])
        home = Path(env["HOME"]).resolve()
        expected_bin = (hb_prefix / "bin") if use_homebrew else (home / ".local" / "bin")
        runner_1 = Path(env["RUNNER_HOMES"].split()[0])
        env["RUNNER_HOMES"] = str(runner_1)

        # Put stale shadowing binaries in the other bin dir that `missing` will add:
        # - when use_homebrew=True: stale binaries in ~/.local/bin (which is missing from .path);
        # - when use_homebrew=False: stale binaries in a read-only Homebrew prefix returned by
        #   homebrew_prefix() (which is missing from .path).
        extra_override = ""
        if use_homebrew:
            shadow_dir = home / ".local" / "bin"
            shadow_dir.mkdir(parents=True, exist_ok=True)
        else:
            ro_hb = tmp_path / "ro-system-homebrew"
            shadow_dir = ro_hb / "bin"
            shadow_dir.mkdir(parents=True, exist_ok=True)
            extra_override = f'homebrew_prefix() {{ printf "%s" "{ro_hb}"; }}; '
        for tool in ("deno", "archgate", "superman"):
            stale = shadow_dir / tool
            stale.write_text("#!/bin/sh\nexit 1\n")
            stale.chmod(0o755)

        # .path ALREADY starts with expected_bin, while other bin_dirs are missing!
        (runner_1 / ".path").write_text(f"{expected_bin}:/usr/bin:/bin\n")

        cmd = (
            f'source "{PROVISION}"; {_override_pins()}{extra_override}'
            "main --user-mode --doctor-prereqs-only"
        )
        first = _run_bash(cmd, env, bash_bin=bash_bin)
        assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"

        entries = (runner_1 / ".path").read_text().strip().split(":")
        assert entries[0] == str(expected_bin), entries
        assert entries.count(str(expected_bin)) == 1, entries
        assert str(shadow_dir) in entries
        assert entries.index(str(expected_bin)) < entries.index(str(shadow_dir))

        second = _run_bash(cmd, env, bash_bin=bash_bin)
        assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
        assert f"updated {runner_1 / '.path'}" not in second.stdout
        assert (runner_1 / ".path").read_text().strip().split(":") == entries

    @pytest.mark.parametrize("bash_bin", BASH_INTERPRETERS)
    def test_glob_metacharacters_in_runner_path_do_not_pathname_expand(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        """Finding #3: `*`, `?`, and `[...]` in `.path` entries must not expand against cwd."""
        env = _sandbox_env(tmp_path, create_homebrew=True, bash_bin=bash_bin)
        runner_1 = Path(env["RUNNER_HOMES"].split()[0])
        env["RUNNER_HOMES"] = str(runner_1)

        decoy_cwd = tmp_path / "decoy-cwd"
        decoy_cwd.mkdir()
        (decoy_cwd / "glob_expanded_a").write_text("")
        (decoy_cwd / "glob_expanded_b").write_text("")
        (tmp_path / "bracket1").mkdir()
        (tmp_path / "bracket2").mkdir()

        wild_star = "glob*"
        wild_bracket = f"{tmp_path}/bracket[12]"
        (runner_1 / ".path").write_text(f"{wild_star}:{wild_bracket}:/usr/bin:/bin\n")

        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            env,
            bash_bin=bash_bin,
            cwd=decoy_cwd,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        entries = (runner_1 / ".path").read_text().strip().split(":")
        assert wild_star in entries, entries
        assert wild_bracket in entries, entries
        assert "glob_expanded_a" not in entries
        assert f"{tmp_path}/bracket1" not in entries

    @pytest.mark.parametrize("bash_bin", BASH_INTERPRETERS)
    def test_verify_user_mode_runner_path_ignores_directories_and_fails_closed(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        """Finding #4: directories named after tools are skipped; missing/shadowed files fail closed."""
        env = _sandbox_env(tmp_path, create_homebrew=True, bash_bin=bash_bin)
        hb_bin = Path(env["USER_MODE_HOMEBREW_PREFIX"]) / "bin"
        runner_1 = Path(env["RUNNER_HOMES"].split()[0])
        env["RUNNER_HOMES"] = str(runner_1)

        setup = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            env,
            bash_bin=bash_bin,
        )
        assert setup.returncode == 0, setup.stderr

        # 1. A directory named `deno` earlier on .path must NOT be treated as an executable binary.
        dir_with_subdir = tmp_path / "dir-with-deno-subdir"
        (dir_with_subdir / "deno").mkdir(parents=True)
        (runner_1 / ".path").write_text(f"{dir_with_subdir}:{hb_bin}:/usr/bin:/bin\n")
        ok_subdir = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            "verify_deno_runnable",
            env,
            bash_bin=bash_bin,
        )
        assert ok_subdir.returncode == 0, f"stdout={ok_subdir.stdout}\nstderr={ok_subdir.stderr}"

        # 2. An executable FILE named `deno` earlier on .path must fail closed.
        shadow_bin = tmp_path / "shadow-file-bin"
        shadow_bin.mkdir()
        (shadow_bin / "deno").write_text("#!/bin/sh\necho 'deno 2.9.9'\n")
        (shadow_bin / "deno").chmod(0o755)
        (runner_1 / ".path").write_text(f"{shadow_bin}:{hb_bin}:/usr/bin:/bin\n")
        bad_shadow = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            f'verify_user_mode_runner_path "{hb_bin}" "deno" "{hb_bin / "deno"}"',
            env,
            bash_bin=bash_bin,
        )
        assert bad_shadow.returncode != 0
        assert "resolves deno to" in bad_shadow.stdout

        # 3. No executable file matching `deno` anywhere in .path (`resolved=""`) must fail closed.
        (hb_bin / "deno").unlink()
        (runner_1 / ".path").write_text(f"{dir_with_subdir}:{hb_bin}:/usr/bin:/bin\n")
        bad_empty = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            f'verify_user_mode_runner_path "{hb_bin}" "deno" "{hb_bin / "deno"}"',
            env,
            bash_bin=bash_bin,
        )
        assert bad_empty.returncode != 0
        assert "does not resolve deno to an executable file" in bad_empty.stdout

    def test_verify_user_mode_superman_tree_checks_src_dir_and_entrypoint_mode_and_owner(
        self, tmp_path: Path
    ) -> None:
        """Finding #5: $tree_dir/src and $tree_dir/src/main.ts mode/owner are verified."""
        env = _sandbox_env(tmp_path, create_homebrew=True)
        hb_prefix = Path(env["USER_MODE_HOMEBREW_PREFIX"])
        setup = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            env,
        )
        assert setup.returncode == 0, setup.stderr

        tree_dir = hb_prefix / "lib" / "superman" / f"superman-{PINNED_SUPERMAN_COMMIT}"
        src_dir = tree_dir / "src"
        main_ts = src_dir / "main.ts"

        # 1. World-writable $tree_dir/src (0o777) must fail closed.
        src_dir.chmod(0o777)
        bad_src_dir = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            "verify_superman_runnable",
            env,
        )
        assert bad_src_dir.returncode != 0
        assert "writable by every user" in bad_src_dir.stdout
        src_dir.chmod(0o755)

        # 2. World-writable $tree_dir/src/main.ts (0o666) must fail closed.
        main_ts.chmod(0o666)
        bad_main_mode = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            "verify_superman_runnable",
            env,
        )
        assert bad_main_mode.returncode != 0
        assert "world-writable" in bad_main_mode.stdout
        main_ts.chmod(0o644)

        # 3. Foreign-owned $tree_dir/src/main.ts must fail closed.
        foreign_main_env = dict(
            env,
            STUB_BINARY_OWNER_TARGET=str(main_ts),
            STUB_BINARY_OWNER="otheruser",
        )
        bad_main_owner = _run_bash(
            f'source "{PROVISION}"; parse_args --user-mode; configure_user_mode; '
            "verify_superman_runnable",
            foreign_main_env,
        )
        assert bad_main_owner.returncode != 0
        assert "owned by 'otheruser', expected runner user or current user" in bad_main_owner.stdout

    def test_homebrew_bin_usable_but_lib_unusable_falls_back_to_dot_local(
        self, tmp_path: Path
    ) -> None:
        """Finding #6: usable /opt/homebrew/bin with root-owned/unwritable /opt/homebrew/lib falls back."""
        env = _sandbox_env(tmp_path, create_homebrew=True)
        hb_lib = Path(env["USER_MODE_HOMEBREW_PREFIX"]) / "lib"
        home_resolved = Path(env["HOME"]).resolve()

        root_lib_env = dict(
            env,
            STUB_DIR_OWNER_TARGET=str(hb_lib),
            STUB_DIR_OWNER_TARGET_REAL=str(hb_lib.resolve()),
            STUB_DIR_OWNER="root",
        )
        res_owner = _run_bash(f'source "{PROVISION}"; select_user_mode_prefix', root_lib_env)
        assert res_owner.returncode == 0, res_owner.stderr
        assert res_owner.stdout == str(home_resolved / ".local")

        if os.geteuid() != 0:
            hb_lib.chmod(0o555)
            try:
                res_ro = _run_bash(f'source "{PROVISION}"; select_user_mode_prefix', env)
                assert res_ro.returncode == 0, res_ro.stderr
                assert res_ro.stdout == str(home_resolved / ".local")
            finally:
                hb_lib.chmod(0o755)

    def test_auto_discovery_under_home_skips_foreign_owned_runner_dir(self, tmp_path: Path) -> None:
        """Finding #7: auto-discovered $HOME/actions-runner* skips foreign-owned dirs in --user-mode."""
        env = _sandbox_env(tmp_path, create_homebrew=True)
        runner_1, runner_2 = (Path(p) for p in env["RUNNER_HOMES"].split())
        env["RUNNER_HOMES"] = ""
        env["STUB_DIR_OWNER_TARGET"] = str(runner_2)
        env["STUB_DIR_OWNER_TARGET_REAL"] = str(runner_2.resolve())
        env["STUB_DIR_OWNER"] = "otheruser"

        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            env,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert (runner_1 / ".env").is_file()
        assert not (runner_2 / ".env").exists()
        assert not Path(env["STUB_SUDO_LOG"]).exists()

    @pytest.mark.parametrize("bash_bin", BASH_INTERPRETERS)
    def test_symlinked_home_does_not_duplicate_dot_local_bin_in_runner_path(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        """Finding #8: symlinked $HOME canonicalizes cleanly without duplicating .local/bin."""
        env = _sandbox_env(tmp_path, create_homebrew=False, bash_bin=bash_bin)
        real_home = Path(env["HOME"]).resolve()
        sym_home = tmp_path / "symlinked-home"
        sym_home.symlink_to(real_home)
        env["HOME"] = str(sym_home)
        runner_1 = sym_home / "actions-runner-1"
        env["RUNNER_HOMES"] = str(runner_1)

        res = _run_bash(
            f'source "{PROVISION}"; {_override_pins()}main --user-mode --doctor-prereqs-only',
            env,
            bash_bin=bash_bin,
        )
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        entries = (runner_1 / ".path").read_text().strip().split(":")
        local_bin_entries = [e for e in entries if e.endswith("/.local/bin")]
        assert local_bin_entries == [str(real_home / ".local" / "bin")], entries
