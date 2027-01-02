"""Sandbox tests for the pnpm install in provision-host.sh.

provision-host.sh installs Node.js + npm but not pnpm. GitHub-hosted
runners ship pnpm pre-installed; a bare self-hosted host does not, so the
pnpm install step in CI dies with "pnpm: command not found" (exit 127).
The ensure_pnpm() function closes that gap: it installs the pinned
PNPM_VERSION through npm as the tool user, into the same prefix that
ensure_node_linux repoints, whose bin directory is already on the runner
PATH.

The script is SOURCED by these tests, not executed: the functions under
test are extracted verbatim and driven against a sandbox with stubbed
npm/pnpm commands, so no real install happens on the host.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

PROVISION = (
    Path(__file__).resolve().parents[1]
    / "github_runners_for_repo"
    / "scripts"
    / "provision-host.sh"
)

PNPM_VERSION = "12.29.0"

# Link only the utilities needed by the extracted functions. Host node and
# pnpm must never decide which branch ensure_pnpm takes.
REQUIRED_BINARIES = ("bash", "env", "id")


def _function_source(*names: str) -> str:
    """Extract the named shell functions from provision-host.sh.

    The functions are copied verbatim out of the script, so the test drives
    the shipped code and not a copy of it. A function the script does not
    have is emitted as an empty definition instead of raising.
    """
    lines = PROVISION.read_text().splitlines()
    chunks = []
    for name in names:
        start = next(
            (i for i, line in enumerate(lines) if line.startswith(name + "() {")),
            None,
        )
        if start is None:
            chunks.append(name + "() { :; }")
            continue
        end = next(i for i in range(start, len(lines)) if lines[i] == "}")
        chunks.append("\n".join(lines[start : end + 1]))
    return "\n".join(chunks)


def _run_ensure_pnpm(
    tmp_path: Path,
    pnpm_present: bool,
) -> subprocess.CompletedProcess[str]:
    """Run ensure_pnpm() in a sandbox with stubbed npm/pnpm commands."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sysbin = tmp_path / "sysbin"
    sysbin.mkdir()
    host_path = os.environ.get("PATH", "")
    for name in REQUIRED_BINARIES:
        target = shutil.which(name, path=host_path)
        assert target is not None, f"missing required host binary {name}"
        (sysbin / name).symlink_to(target)
    home = tmp_path / "home"
    home.mkdir()

    log_file = tmp_path / "npm-calls.log"

    npm_stub = bin_dir / "npm"
    npm_stub.write_text(f'#!/usr/bin/env bash\necho "npm $@" >> "{log_file}"\nexit 0\n')
    npm_stub.chmod(0o755)

    if pnpm_present:
        pnpm_stub = bin_dir / "pnpm"
        pnpm_stub.write_text('#!/usr/bin/env bash\necho "12.29.0"\nexit 0\n')
        pnpm_stub.chmod(0o755)

    script_lines = [
        "set -euo pipefail",
        f'PNPM_VERSION="{PNPM_VERSION}"',
        f'NPM_PREFIX="{home}/.npm"',
        _function_source("log", "resolve_tool_dirs", "ensure_pnpm"),
        "runner_user() { echo runner; }",
        'user_home() { echo "$HOME"; }',
        "homebrew_prefix() { return 1; }",
        # In the sandbox TOOL_USER == the invoking user, so as_tool_user
        # just runs the command directly. Stub it to skip the user-switch.
        'as_tool_user() { "$@"; }',
        "ensure_pnpm",
    ]
    script = "\n".join(script_lines)

    env = os.environ.copy()
    env["HOME"] = str(home)
    env["PATH"] = f"{bin_dir}{os.pathsep}{sysbin}"
    assert shutil.which("node", path=env["PATH"]) is None
    resolved_pnpm = shutil.which("pnpm", path=env["PATH"])
    if pnpm_present:
        assert resolved_pnpm == str(bin_dir / "pnpm")
    else:
        assert resolved_pnpm is None

    return subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TestEnsurePnpm:
    """ensure_pnpm() installs the pinned pnpm through npm as the tool user."""

    def test_installs_pnpm_when_missing(self, tmp_path: Path) -> None:
        """pnpm absent from PATH -> npm install -g pnpm@<pinned version>."""
        result = _run_ensure_pnpm(tmp_path, pnpm_present=False)
        assert result.returncode == 0, f"failed: {result.stderr}"
        log_file = tmp_path / "npm-calls.log"
        calls = log_file.read_text()
        assert f"npm install -g pnpm@{PNPM_VERSION}" in calls, (
            f"expected npm install -g pnpm@{PNPM_VERSION}, got: {calls!r}"
        )
        assert "installing pnpm" in result.stdout

    def test_skips_when_pnpm_present(self, tmp_path: Path) -> None:
        """pnpm already on PATH -> no npm install, logs the version."""
        result = _run_ensure_pnpm(tmp_path, pnpm_present=True)
        assert result.returncode == 0, f"failed: {result.stderr}"
        log_file = tmp_path / "npm-calls.log"
        assert not log_file.exists(), (
            f"npm should not have been called, got: {log_file.read_text()!r}"
        )
        assert "already present" in result.stdout
