"""Sandbox tests for the container fleet's entrypoint (scripts/colima-ci/entrypoint.sh).

The entrypoint registers the container on its first start and then execs the
runner. Two properties are load-bearing for a public repo's fleet and are
pinned here against the shipped file:

- the registration token reaches `config.sh` and nothing else: the runner
  hands its own environment to every job, so a token left in the runner's
  environment would be readable by any job for as long as it stays valid;
- a self-update interrupted between `bin.<old>` and `bin` — which leaves `bin`
  as a dangling symlink — is recovered instead of crash-looping the container.

The real runner is replaced by two fakes that record what they were given.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "scripts" / "colima-ci" / "entrypoint.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the entrypoint needs bash")

TOKEN = "gha-reg-token-do-not-leak"


def _fake(name: str, body: str) -> str:
    return f"#!/usr/bin/env bash\n{body}\n"


CONFIG_SH = _fake(
    "config.sh",
    'printf \'%s\\n\' "$@" > "$RUNNER_ROOT/config.args"\n'
    'printf \'%s\' "${RUNNER_TOKEN-unset}" > "$RUNNER_ROOT/config.token"\n'
    'touch "$RUNNER_ROOT/.runner"\n',
)

RUN_SH = _fake(
    "run.sh",
    'printf \'%s\' "${RUNNER_TOKEN-unset}" > "$RUNNER_ROOT/run.token"\n'
    "{ [[ -e bin && -x bin/Runner.Listener ]] && echo intact || echo missing; }"
    ' > "$RUNNER_ROOT/run.bin"\n',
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


def _start(root: Path, **env: str | None) -> subprocess.CompletedProcess[str]:
    full = {
        "RUNNER_ROOT": str(root),
        "RUNNER_URL": "https://github.com/r3dlex",
        "RUNNER_TOKEN": TOKEN,
        "RUNNER_NAME": "r3dlex-linux-x64-9",
        "RUNNER_LABELS": "ubuntu-latest",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    full.update({key: value for key, value in env.items() if value is not None})
    for key, value in env.items():
        if value is None:
            full.pop(key, None)
    return subprocess.run(
        ["bash", str(root / "entrypoint.sh")],
        env=full,
        capture_output=True,
        text=True,
        check=False,
    )


def _args(root: Path) -> list[str]:
    return (root / "config.args").read_text().splitlines()


def test_first_start_registers_with_the_token_and_the_locked_flags(runner_root: Path) -> None:
    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / ".runner").exists()
    assert (runner_root / "config.token").read_text() == TOKEN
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


def test_the_runner_process_never_sees_the_registration_token(runner_root: Path) -> None:
    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / "run.token").read_text() == "unset"
    assert TOKEN not in result.stdout + result.stderr


def test_a_registered_container_skips_registration_but_still_hides_the_token(
    runner_root: Path,
) -> None:
    (runner_root / ".runner").write_text("already registered\n")

    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert not (runner_root / "config.args").exists()
    assert (runner_root / "run.token").read_text() == "unset"


def test_a_missing_token_fails_the_first_start_before_any_registration(runner_root: Path) -> None:
    result = _start(runner_root, RUNNER_TOKEN=None)

    assert result.returncode != 0
    assert "RUNNER_TOKEN is required" in result.stderr
    assert not (runner_root / "config.args").exists()
    assert not (runner_root / "run.token").exists()


def test_a_dangling_bin_symlink_is_recovered(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")
    newest = runner_root / "bin.2.338.2"
    newest.mkdir()
    (newest / "Runner.Listener").write_text("#!/usr/bin/env bash\n")
    (newest / "Runner.Listener").chmod(0o755)
    (runner_root / "bin").symlink_to(runner_root / "bin.2.338.0")

    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / "run.bin").read_text().strip() == "intact"
    assert (runner_root / "bin").resolve() == newest


def test_an_intact_bin_is_left_alone(runner_root: Path) -> None:
    (runner_root / ".runner").write_text("already registered\n")
    (runner_root / "bin").mkdir()
    (runner_root / "bin" / "Runner.Listener").write_text("#!/usr/bin/env bash\n")
    (runner_root / "bin" / "Runner.Listener").chmod(0o755)
    before = (runner_root / "bin").stat().st_ino

    result = _start(runner_root)

    assert result.returncode == 0, result.stderr
    assert (runner_root / "run.bin").read_text().strip() == "intact"
    assert (runner_root / "bin").stat().st_ino == before
    assert not (runner_root / "bin").is_symlink()
