"""Sandbox tests for the container fleet's entrypoint (scripts/colima-ci/entrypoint.sh).

The entrypoint supports two modes:

- `--register-only`: repairs `bin` if needed, exits 0 immediately if `.runner`
  already exists, otherwise reads the registration token from stdin (when
  `RUNNER_TOKEN` is unset), `RUNNER_TOKEN_FILE`, or `RUNNER_TOKEN` fallback,
  runs `config.sh`, unsets token variables, and exits 0 without starting
  `run.sh`.
- normal mode: repairs `bin` if needed, refuses to run unregistered without a
  token source, unsets token variables as defense-in-depth, and execs `run.sh`.

Both modes also recover `bin` from the highest versioned `bin.*` directory
with an executable `Runner.Listener`, skipping stray `bin.bak` or partial
`bin.<newer>` trees.

The real runner is replaced by two fakes that record what they were given.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "scripts" / "colima-ci" / "entrypoint.sh"
SHARED_ENTRYPOINT = (
    Path(__file__).resolve().parents[1] / "scripts" / "ci-images" / "shared" / "entrypoint.sh"
)
PROFILES = ("base", "node-deno", "python", "rust-go")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the entrypoint needs bash")

TOKEN = "gha-reg-token-do-not-leak"


def _fake(body: str) -> str:
    return f"#!/usr/bin/env bash\n{body}\n"


CONFIG_SH = _fake(
    'printf \'%s\\n\' "$@" > "$RUNNER_ROOT/config.args"\n'
    'printf \'%s\' "${RUNNER_TOKEN-unset}" > "$RUNNER_ROOT/config.token"\n'
    'printf \'%s\' "${RUNNER_TOKEN_FILE-unset}" > "$RUNNER_ROOT/config.token_file"\n'
    'touch "$RUNNER_ROOT/.runner"\n'
)

RUN_SH = _fake(
    'printf \'%s\' "${RUNNER_TOKEN-unset}" > "$RUNNER_ROOT/run.token"\n'
    'printf \'%s\' "${RUNNER_TOKEN_FILE-unset}" > "$RUNNER_ROOT/run.token_file"\n'
    "{ [[ -e bin && -x bin/Runner.Listener ]] && echo intact || echo missing; }"
    ' > "$RUNNER_ROOT/run.bin"\n'
)


@pytest.fixture
def runner_root(tmp_path: Path) -> Path:
    root = tmp_path / "runner"
    root.mkdir()
    shutil.copy(ENTRYPOINT, root / "entrypoint.sh")
    for name, text in (("config.sh", CONFIG_SH), ("run.sh", RUN_SH)):
        path = root / name
        path.write_text(text)
        path.chmod(0o755)
    return root


def _make_bin_dir(root: Path, name: str, *, listener: bool = True, executable: bool = True) -> Path:
    bin_dir = root / name
    bin_dir.mkdir()
    if listener:
        listener_path = bin_dir / "Runner.Listener"
        listener_path.write_text("#!/usr/bin/env bash\n")
        listener_path.chmod(0o755 if executable else 0o644)
    return bin_dir


def _start(
    root: Path,
    *cli_args: str,
    stdin: str | None = None,
    **env: str | None,
) -> subprocess.CompletedProcess[str]:
    full = {
        "RUNNER_ROOT": str(root),
        "RUNNER_URL": "https://github.com/r3dlex",
        "RUNNER_NAME": "r3dlex-linux-x64-9",
        "RUNNER_LABELS": "ubuntu-latest",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    full.update({key: value for key, value in env.items() if value is not None})
    for key, value in env.items():
        if value is None:
            full.pop(key, None)
    return subprocess.run(
        ["bash", str(root / "entrypoint.sh"), *cli_args],
        env=full,
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def _args(root: Path) -> list[str]:
    return (root / "config.args").read_text().splitlines()


def test_register_only_reads_token_from_stdin_and_skips_run_sh(runner_root: Path) -> None:
    result = _start(runner_root, "--register-only", stdin=f"{TOKEN}\n")

    assert result.returncode == 0, result.stderr
    assert (runner_root / ".runner").exists()
    assert (runner_root / "config.token").read_text() == "unset"
    assert not (runner_root / "run.token").exists()
    assert TOKEN not in result.stdout + result.stderr
    args = _args(runner_root)
    for flag, value in (
        ("--url", "https://github.com/r3dlex"),
        ("--token", TOKEN),
        ("--name", "r3dlex-linux-x64-9"),
        ("--labels", "ubuntu-latest"),
        ("--work", "_work"),
    ):
        assert args[args.index(flag) + 1] == value, args
    for flag in ("--unattended", "--disableupdate", "--replace"):
        assert flag in args, args


def test_register_only_accepts_runner_org_fallback(runner_root: Path) -> None:
    result = _start(
        runner_root,
        "--register-only",
        stdin=f"{TOKEN}\n",
        RUNNER_URL=None,
        RUNNER_ORG="r3dlex",
    )

    assert result.returncode == 0, result.stderr
    args = _args(runner_root)
    assert args[args.index("--url") + 1] == "https://github.com/r3dlex"


def test_register_only_is_idempotent_when_already_registered(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")

    result = _start(runner_root, "--register-only", stdin="")

    assert result.returncode == 0, result.stderr
    assert not (runner_root / "config.args").exists()
    assert not (runner_root / "run.token").exists()


@pytest.mark.parametrize("payload", ["", "\n", "   \n", "\r\n"])
def test_register_only_fails_on_empty_or_blank_stdin(runner_root: Path, payload: str) -> None:
    result = _start(runner_root, "--register-only", stdin=payload)

    assert result.returncode != 0
    assert "registration token is required" in result.stderr
    assert not (runner_root / "config.args").exists()
    assert not (runner_root / ".runner").exists()
    assert not (runner_root / "run.token").exists()


def test_register_only_reads_runner_token_file(runner_root: Path, tmp_path: Path) -> None:
    token_file = tmp_path / "reg.token"
    token_file.write_text(f"{TOKEN}\n")

    result = _start(runner_root, "--register-only", stdin="", RUNNER_TOKEN_FILE=str(token_file))

    assert result.returncode == 0, result.stderr
    assert (runner_root / "config.token").read_text() == "unset"
    assert (runner_root / "config.token_file").read_text() == "unset"
    assert not (runner_root / "run.token").exists()
    args = _args(runner_root)
    assert args[args.index("--token") + 1] == TOKEN


def test_register_only_fails_on_unreadable_token_file(runner_root: Path, tmp_path: Path) -> None:
    missing = tmp_path / "missing.token"

    result = _start(
        runner_root, "--register-only", stdin=f"{TOKEN}\n", RUNNER_TOKEN_FILE=str(missing)
    )

    assert result.returncode != 0
    assert "RUNNER_TOKEN_FILE is not readable" in result.stderr
    assert not (runner_root / "config.args").exists()


def test_register_only_falls_back_to_runner_token_env(runner_root: Path) -> None:
    result = _start(runner_root, "--register-only", stdin="", RUNNER_TOKEN=TOKEN)

    assert result.returncode == 0, result.stderr
    assert not (runner_root / "run.token").exists()
    args = _args(runner_root)
    assert args[args.index("--token") + 1] == TOKEN


def test_unknown_argument_fails_loudly(runner_root: Path) -> None:
    result = _start(runner_root, "--unexpected")

    assert result.returncode != 0
    assert "usage: entrypoint.sh [--register-only]" in result.stderr


def test_normal_mode_refuses_to_run_unregistered_without_a_token(runner_root: Path) -> None:
    result = _start(runner_root, stdin=f"{TOKEN}\n")

    assert result.returncode != 0
    assert "RUNNER_TOKEN" in result.stderr
    assert not (runner_root / "config.args").exists()
    assert not (runner_root / "run.token").exists()


def test_normal_mode_fallback_unsets_token_before_exec_run_sh(runner_root: Path) -> None:
    result = _start(runner_root, RUNNER_TOKEN=TOKEN)

    assert result.returncode == 0, result.stderr
    assert (runner_root / ".runner").exists()
    assert (runner_root / "config.token").read_text() == "unset"
    assert (runner_root / "run.token").read_text() == "unset"
    assert (runner_root / "run.token_file").read_text() == "unset"
    assert TOKEN not in result.stdout + result.stderr


def test_normal_mode_registered_container_clears_leaked_token_vars(
    runner_root: Path,
    tmp_path: Path,
) -> None:
    (runner_root / ".runner").write_text("already registered\n")
    token_file = tmp_path / "reg.token"
    token_file.write_text(f"{TOKEN}\n")

    result = _start(
        runner_root,
        RUNNER_URL=None,
        RUNNER_NAME=None,
        RUNNER_TOKEN=TOKEN,
        RUNNER_TOKEN_FILE=str(token_file),
    )

    assert result.returncode == 0, result.stderr
    assert not (runner_root / "config.args").exists()
    assert (runner_root / "run.token").read_text() == "unset"
    assert (runner_root / "run.token_file").read_text() == "unset"


def test_dangling_bin_symlink_is_recovered(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")
    newest = _make_bin_dir(runner_root, "bin.2.338.2")
    (runner_root / "bin").symlink_to(runner_root / "bin.2.338.0")

    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / "run.bin").read_text().strip() == "intact"
    assert (runner_root / "bin").resolve() == newest


def test_bin_bak_and_partial_newer_dir_do_not_mask_working_bin(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")
    _make_bin_dir(runner_root, "bin.bak", listener=False)
    _make_bin_dir(runner_root, "bin.2.339.0", listener=False)
    _make_bin_dir(runner_root, "bin.2.338.10", executable=False)
    working = _make_bin_dir(runner_root, "bin.2.338.2")
    _make_bin_dir(runner_root, "bin.2.338.1")
    (runner_root / "bin").symlink_to(runner_root / "bin.missing")

    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / "run.bin").read_text().strip() == "intact"
    assert (runner_root / "bin").resolve() == working


def test_missing_bin_without_candidates_does_not_crash_recovery(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")

    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / "run.bin").read_text().strip() == "missing"
    assert not (runner_root / "bin").exists()


def test_register_only_repairs_dangling_bin_even_when_already_registered(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")
    working = _make_bin_dir(runner_root, "bin.2.338.2")
    (runner_root / "bin").symlink_to(runner_root / "bin.2.338.0")

    result = _start(runner_root, "--register-only", stdin="")

    assert result.returncode == 0, result.stderr
    assert (runner_root / "bin").resolve() == working
    assert not (runner_root / "run.token").exists()


def test_an_intact_bin_is_left_alone(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")
    _make_bin_dir(runner_root, "bin")
    before = (runner_root / "bin").stat().st_ino

    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / "run.bin").read_text().strip() == "intact"
    assert (runner_root / "bin").stat().st_ino == before
    assert not (runner_root / "bin").is_symlink()


def test_entrypoint_copies_are_byte_identical() -> None:
    assert ENTRYPOINT.read_bytes() == SHARED_ENTRYPOINT.read_bytes()


@pytest.mark.parametrize("profile", PROFILES)
def test_profile_defaults_registration_label(runner_root: Path, profile: str) -> None:
    result = _start(
        runner_root,
        "--register-only",
        stdin=f"{TOKEN}\n",
        CI_IMAGE_PROFILE=profile,
        RUNNER_LABELS=None,
    )

    assert result.returncode == 0, result.stderr
    args = _args(runner_root)
    assert args[args.index("--labels") + 1] == f"ci-image-{profile}"
    assert TOKEN not in result.stdout + result.stderr


def test_profile_allows_unrelated_labels_with_one_exact_selector(runner_root: Path) -> None:
    labels = "ubuntu-latest,ci-image-node-deno,linux,x64"
    result = _start(
        runner_root,
        "--register-only",
        stdin=f"{TOKEN}\n",
        CI_IMAGE_PROFILE="node-deno",
        RUNNER_LABELS=labels,
    )

    assert result.returncode == 0, result.stderr
    args = _args(runner_root)
    assert args[args.index("--labels") + 1] == labels


@pytest.mark.parametrize(
    ("labels", "message"),
    [
        ("ubuntu-latest", "exactly one ci-image-* selector"),
        ("", "exactly one ci-image-* selector"),
        (" ci-image-python", "conflicting profile selector"),
        ("ci-image-python, ci-image-base", "conflicting profile selector"),
        ("ci-image-python,\tci-image-base", "conflicting profile selector"),
        ("ci-image-python-extra", "conflicting profile selector"),
        ("ubuntu-latest,ci-image-python2", "conflicting profile selector"),
        ("ci-image-python,ci-image-base", "conflicting profile selector"),
        ("ci-image-base,ci-image-python", "conflicting profile selector"),
        ("ci-image-python,ci-image-python", "exactly one ci-image-* selector"),
        ("ci-image-python-extra,ci-image-python", "conflicting profile selector"),
    ],
)
def test_profile_rejects_missing_conflicting_duplicate_and_near_miss_selectors(
    runner_root: Path, labels: str, message: str
) -> None:
    result = _start(
        runner_root,
        "--register-only",
        stdin=f"{TOKEN}\n",
        CI_IMAGE_PROFILE="python",
        RUNNER_LABELS=labels,
    )

    assert result.returncode != 0
    assert message in result.stderr
    assert "ci-image-python" in result.stderr
    assert not (runner_root / "config.args").exists()
    assert not (runner_root / "run.token").exists()


@pytest.mark.parametrize("profile", ["", "unknown", "latest"])
def test_entrypoint_rejects_unknown_profile(runner_root: Path, profile: str) -> None:
    result = _start(
        runner_root,
        "--register-only",
        stdin=f"{TOKEN}\n",
        CI_IMAGE_PROFILE=profile,
        RUNNER_LABELS=None,
    )

    assert result.returncode != 0
    assert "unknown profile" in result.stderr
    assert not (runner_root / "config.args").exists()
    assert not (runner_root / "run.token").exists()


def test_profile_label_mismatch_fails_even_when_already_registered(
    runner_root: Path,
) -> None:
    (runner_root / ".runner").write_text("already registered\n")

    result = _start(
        runner_root,
        CI_IMAGE_PROFILE="base",
        RUNNER_LABELS="ubuntu-latest",
    )

    assert result.returncode != 0
    assert "exactly one ci-image-* selector" in result.stderr
    assert not (runner_root / "run.token").exists()
