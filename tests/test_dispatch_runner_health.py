"""Sandbox tests for the runner-health dispatcher and x64 label helper."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DISPATCH = REPO / "scripts" / "dispatch-runner-health.sh"
INSTALL = REPO / "scripts" / "install-runner-health-dispatch.sh"


def test_dispatch_requires_a_token() -> None:
    env = os.environ.copy()
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    completed = subprocess.run(
        ["bash", str(DISPATCH)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 2
    assert "GH_TOKEN" in completed.stderr


def test_install_sandbox_writes_units_without_systemctl(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["SANDBOX"] = "1"
    env["SANDBOX_ROOT"] = str(tmp_path)
    completed = subprocess.run(
        ["bash", str(INSTALL)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    script = tmp_path / "dispatch-runner-health.sh"
    timer = tmp_path / "systemd" / "runner-health-dispatch.timer"
    service = tmp_path / "systemd" / "runner-health-dispatch.service"
    assert script.is_file()
    assert script.stat().st_mode & stat.S_IXUSR
    assert "OnUnitActiveSec=15min" in timer.read_text()
    assert "dispatch-runner-health.sh" in service.read_text()
    assert "actions.runner" not in service.read_text()
