"""The hybrid-lane contracts must not be broken by accident."""

from __future__ import annotations

import os
import re
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
ACTIONS = ROOT / ".github" / "actions"

NON_MATRIX_CI = {
    "build.yml": ("Build (self-hosted)", "build"),
    "lint.yml": ("Lint (self-hosted)", "lint"),
    "coverage.yml": ("Coverage (self-hosted)", "coverage"),
    "ty.yml": ("ty (self-hosted)", "ty"),
    "archgate.yml": ("archgate (self-hosted)", "archgate"),
    "deptry-pip-audit.yml": ("deptry-pip-audit (self-hosted)", "deptry-pip-audit"),
    "pr-issue-link.yml": ("pr-issue-link (self-hosted)", "pr-issue-link"),
    "secrets-scan.yml": ("secrets-scan (self-hosted)", "secrets-scan"),
}

TEST_LEGS = ["3.11", "3.12", "3.13"]

_JOB_KEY = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_-]*):$", re.MULTILINE)
_JOB_NAME = re.compile(r"^    name: (.+)$", re.MULTILINE)
_RUNS_ON = re.compile(r"^    runs-on: (.+)$", re.MULTILINE)
_NEEDS = re.compile(r"^    needs: (.+)$", re.MULTILINE)
_JOB_IF = re.compile(r"^    if: (.+)$", re.MULTILINE)
_JOB_CONTINUE_ON_ERROR = re.compile(r"^    continue-on-error: (.+)$", re.MULTILINE)
_JOB_OUTPUTS = re.compile(r"^    outputs:", re.MULTILINE)
_STEP_ID_MARK = re.compile(r"^(?:      - |        )id: mark$", re.MULTILINE)


def _workflow_text(filename: str) -> str:
    return (WORKFLOWS / filename).read_text()


def _action_text(name: str) -> str:
    return (ACTIONS / name / "action.yml").read_text()


def _find_step_line(
    lines: list[str],
    needle: str,
    start: int,
    end: int,
    context: str,
) -> int:
    """Return the index of needle within lines[start:end], or raise with context."""
    try:
        return lines.index(needle, start, end)
    except ValueError:
        raise ValueError(f"{context}: no line {needle!r} within lines {start + 1}-{end}") from None


def _action_step(name: str, step_name: str, inputs: dict[str, str]) -> tuple[str, dict[str, str]]:
    lines = _action_text(name).splitlines()
    step_line = f"    - name: {step_name}"
    starts = [index for index, line in enumerate(lines) if line == step_line]
    if len(starts) != 1:
        raise ValueError(f"{name}: expected one step named {step_name!r}, found {len(starts)}")
    start = starts[0]
    end = next(
        (index for index in range(start + 1, len(lines)) if lines[index].startswith("    - ")),
        len(lines),
    )
    context = f"{name} step {step_name!r}"
    run = _find_step_line(lines, "      run: |", start, end, context)
    env_start = _find_step_line(lines, "      env:", start, run, context)
    env: dict[str, str] = {}
    for line in lines[env_start + 1 : run]:
        if not line.strip():
            continue
        key, separator, value = line.strip().partition(":")
        expression = value.strip()
        input_match = re.fullmatch(r"\$\{\{\s*inputs\.([A-Za-z0-9_-]+)\s*\}\}", expression)
        if not separator or not key or not expression:
            raise ValueError(f"{context}: unsupported env line {line!r}")
        if input_match:
            input_name = input_match.group(1)
            if input_name not in inputs:
                raise ValueError(f"{context}: input {input_name!r} was not supplied")
            env[key] = inputs[input_name]
        elif re.fullmatch(r"\$\{\{\s*github\.token\s*\}\}", expression):
            env[key] = "test-token"
        else:
            raise ValueError(f"{context}: unsupported expression {expression!r}")
    script = textwrap.dedent("\n".join(lines[run + 1 : end])).strip() + "\n"
    if "set -euo pipefail" not in script:
        raise ValueError(f"{context}: run script is not fail-closed (missing set -euo pipefail)")
    return script, env


def _inject_mid_script_failure(script: str, context: str) -> str:
    """Insert a failing command right after the fail-closed preamble."""
    lines = script.splitlines()
    preamble = next(
        (index for index, line in enumerate(lines) if line.strip() == "set -euo pipefail"),
        None,
    )
    if preamble is None:
        raise ValueError(f"{context}: no set -euo pipefail line to inject a failure after")
    return "\n".join([*lines[: preamble + 1], "false", *lines[preamble + 1 :]]) + "\n"


def _run_action_step(
    name: str,
    step_name: str,
    *,
    inputs: dict[str, str],
    tmp_path: Path,
    python_exit: int = 0,
    mid_script_failure: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    script, action_env = _action_step(name, step_name, inputs)
    if mid_script_failure:
        script = _inject_mid_script_failure(script, f"{name} step {step_name!r}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    argv_file = tmp_path / "argv"
    stub = bin_dir / "python3"
    stub.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\0\' "$@" > "$ARGV_FILE"\nexit "$STUB_PYTHON_EXIT"\n'
    )
    stub.chmod(0o755)
    process_env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LANG": "C",
        "LC_ALL": "C",
    }
    process_env.update(action_env)
    process_env.update(
        ARGV_FILE=str(argv_file),
        STUB_PYTHON_EXIT=str(python_exit),
    )
    completed = subprocess.run(
        ["bash", "-c", script],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        check=False,
    )
    argv = (
        [argument.decode() for argument in argv_file.read_bytes().split(b"\0")[:-1]]
        if argv_file.exists()
        else []
    )
    return completed, argv


def _job_blocks(text: str) -> dict[str, str]:
    lines = text.splitlines()
    jobs_start = lines.index("jobs:") + 1
    blocks: dict[str, str] = {}
    current: str | None = None
    start = 0
    for index in range(jobs_start, len(lines)):
        match = _JOB_KEY.match(lines[index])
        if match is None:
            continue
        if current is not None:
            blocks[current] = "\n".join(lines[start:index])
        current = match.group(1)
        start = index
    if current is not None:
        blocks[current] = "\n".join(lines[start:])
    return blocks


def _job_name(block: str) -> str:
    match = _JOB_NAME.search(block)
    assert match is not None
    return match.group(1).strip('"')


def _single_runs_on(block: str) -> str:
    matches = _RUNS_ON.findall(block)
    assert len(matches) == 1, matches
    return matches[0]


def test_healthy_path_has_no_hosted_jobs() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        text = _workflow_text(filename)
        assert "overflow-rescue" not in text, filename
        assert "ubuntu-24.04" in text, filename
        blocks = _job_blocks(text)
        for job_id, block in blocks.items():
            runs_on = _single_runs_on(block)
            if runs_on == "ubuntu-24.04":
                conditions = _JOB_IF.findall(block)
                assert conditions, f"{filename} {job_id} is hosted with no if"
                assert "!= 'false'" in conditions[0], f"{filename} {job_id}"


def test_required_checks_always_run_on_the_fleet() -> None:
    for filename, (_display, canonical_name) in NON_MATRIX_CI.items():
        canonical = _job_blocks(_workflow_text(filename))[Path(filename).stem]
        assert _job_name(canonical) == canonical_name
        assert _JOB_IF.findall(canonical) == ["${{ !cancelled() }}"]
        assert _single_runs_on(canonical) == "[self-hosted, Linux]"
        assert "uses: ./.github/actions/ci-overflow-verdict" in canonical
        assert "primary-job:" in canonical
        verdict_action = _action_text("ci-overflow-verdict")
        assert "tools/ci_overflow_verdict.py" in verdict_action
        assert "--primary" in verdict_action
        assert "--once" in verdict_action
        needs = _NEEDS.findall(canonical)[0]
        assert "overflow-probe" not in needs
        assert "self-hosted" in needs
        assert "ubuntu-24.04" not in _single_runs_on(canonical)

    blocks = _job_blocks(_workflow_text("test.yml"))
    for key, version in zip(("311", "312", "313"), TEST_LEGS, strict=True):
        canonical = blocks[f"test-{key}"]
        assert _job_name(canonical) == f"test ({version})"
        assert _JOB_IF.findall(canonical) == ["${{ !cancelled() }}"]
        assert _single_runs_on(canonical) == "[self-hosted, Linux]"
        needs = _NEEDS.findall(canonical)[0]
        assert "overflow-probe" not in needs
        assert "_test-self-hosted" in needs
        assert "uses: ./.github/actions/ci-overflow-verdict" in canonical
        assert "primary-job:" in canonical


def test_gcp_lanes_do_not_rerun_a_real_hosted_failure() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        text = _workflow_text(filename)
        blocks = _job_blocks(text)
        gcp_jobs = [
            job_id for job_id in blocks if "overflow-gcp-run" in job_id and "watch" not in job_id
        ]
        assert gcp_jobs, filename
        for job_id in gcp_jobs:
            condition = _JOB_IF.findall(blocks[job_id])[0]
            assert "outputs.executed != 'true'" in condition, f"{filename} {job_id}"


def test_gcp_watchdogs_bound_a_queued_overflow_job() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        text = _workflow_text(filename)
        assert "tools/ci_overflow_watch.py" in text, filename
        blocks = _job_blocks(text)
        watches = [job_id for job_id in blocks if job_id.endswith("watch") or "-watch-" in job_id]
        assert watches, filename
        for job_id in watches:
            assert _single_runs_on(blocks[job_id]) == "[self-hosted, r3dlex-control]"
            assert "--grace 600" in blocks[job_id]


def test_primary_is_self_hosted_linux_and_never_fails_the_run() -> None:
    for filename, (display_name, _canonical) in NON_MATRIX_CI.items():
        block = _job_blocks(_workflow_text(filename))[f"_{Path(filename).stem}-self-hosted"]
        assert _single_runs_on(block) == "[self-hosted, Linux]"
        assert _JOB_CONTINUE_ON_ERROR.findall(block) == ["true"]
        assert _job_name(block) == display_name
        assert _JOB_OUTPUTS.search(block) is None
        assert _STEP_ID_MARK.search(block) is None


def test_probe_is_self_hosted_only() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        probe = _job_blocks(_workflow_text(filename))[f"_{Path(filename).stem}-overflow-probe"]
        assert _single_runs_on(probe) == "[self-hosted, r3dlex-control]"
        assert "id: queue" in probe
        assert "uses: ./.github/actions/ci-queue-probe" in probe
        assert "watched-step:" in probe
        assert "legs:" in probe
        assert "tools/ci_queue_probe.py" in _action_text("ci-queue-probe")


def test_local_lane_actions_keep_checkout_and_contracts_in_the_caller() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        for job_id, block in _job_blocks(_workflow_text(filename)).items():
            if "uses: ./.github/actions/" not in block:
                continue
            assert job_id.endswith("overflow-probe") or job_id in {
                Path(filename).stem,
                "test-311",
                "test-312",
                "test-313",
            }
            assert block.index("actions/checkout@v4") < block.index("uses: ./.github/actions/")

    probe_action = _action_text("ci-queue-probe")
    assert "using: composite" in probe_action
    for key in (
        "archgate",
        "build",
        "coverage",
        "deptry-pip-audit",
        "lint",
        "pr-issue-link",
        "secrets-scan",
        "ty",
        "311",
        "312",
        "313",
    ):
        assert f"overflow_{key}:" in probe_action
        assert f"steps.queue.outputs.overflow_{key}" in probe_action

    verdict_action = _action_text("ci-overflow-verdict")
    assert "using: composite" in verdict_action
    assert "tools/ci_overflow_verdict.py --once" in verdict_action


def test_queue_probe_action_preserves_argv_and_python_failure(tmp_path: Path) -> None:
    inputs = {
        "grace-seconds": "900",
        "watched-step": "Test (self-hosted) (3.11)",
        "legs": "311=Test (self-hosted) (3.11)\n\nbuild=Build (self-hosted)\n",
    }
    completed, argv = _run_action_step(
        "ci-queue-probe",
        "Queue probe",
        inputs=inputs,
        tmp_path=tmp_path / "success",
    )

    assert completed.returncode == 0, completed.stderr
    assert argv == [
        "tools/ci_queue_probe.py",
        "--grace",
        "900",
        "--step",
        "Test (self-hosted) (3.11)",
        "--leg",
        "311=Test (self-hosted) (3.11)",
        "--leg",
        "build=Build (self-hosted)",
    ]

    failed, failed_argv = _run_action_step(
        "ci-queue-probe",
        "Queue probe",
        inputs=inputs,
        tmp_path=tmp_path / "failure",
        python_exit=23,
    )
    assert failed.returncode == 23, (failed.stdout, failed.stderr)
    assert failed_argv == argv


def test_overflow_verdict_action_preserves_argv_and_python_failure(tmp_path: Path) -> None:
    inputs = {
        "primary-job": "Lint (self-hosted)",
        "watched-step": "Ruff format check",
        "hosted-job": "lint (hosted overflow)",
        "gcp-job": "lint (gcp-x64-run overflow)",
        "vm-job": "lint (gcp-x64-vm overflow)",
    }
    completed, argv = _run_action_step(
        "ci-overflow-verdict",
        "Verdict",
        inputs=inputs,
        tmp_path=tmp_path / "success",
    )

    assert completed.returncode == 0, completed.stderr
    assert argv == [
        "tools/ci_overflow_verdict.py",
        "--once",
        "--primary",
        "Lint (self-hosted)",
        "--step",
        "Ruff format check",
        "--hosted-job",
        "lint (hosted overflow)",
        "--gcp-job",
        "lint (gcp-x64-run overflow)",
        "--vm-job",
        "lint (gcp-x64-vm overflow)",
    ]

    failed, failed_argv = _run_action_step(
        "ci-overflow-verdict",
        "Verdict",
        inputs=inputs,
        tmp_path=tmp_path / "failure",
        python_exit=29,
    )
    assert failed.returncode == 29, (failed.stdout, failed.stderr)
    assert failed_argv == argv


def test_queue_probe_action_fails_closed_on_a_mid_script_failure(tmp_path: Path) -> None:
    inputs = {
        "grace-seconds": "900",
        "watched-step": "Test (self-hosted) (3.11)",
        "legs": "311=Test (self-hosted) (3.11)\n\nbuild=Build (self-hosted)\n",
    }
    completed, argv = _run_action_step(
        "ci-queue-probe",
        "Queue probe",
        inputs=inputs,
        tmp_path=tmp_path / "mid-script-failure",
        mid_script_failure=True,
    )
    assert completed.returncode != 0, (completed.stdout, completed.stderr)
    assert argv == []


def test_overflow_verdict_action_fails_closed_on_a_mid_script_failure(tmp_path: Path) -> None:
    inputs = {
        "primary-job": "Lint (self-hosted)",
        "watched-step": "Ruff format check",
        "hosted-job": "lint (hosted overflow)",
        "gcp-job": "lint (gcp-x64-run overflow)",
        "vm-job": "lint (gcp-x64-vm overflow)",
    }
    completed, argv = _run_action_step(
        "ci-overflow-verdict",
        "Verdict",
        inputs=inputs,
        tmp_path=tmp_path / "mid-script-failure",
        mid_script_failure=True,
    )
    assert completed.returncode != 0, (completed.stdout, completed.stderr)
    assert argv == []


def test_canonical_display_names_keep_the_required_contexts() -> None:
    for filename, (_display, canonical_name) in NON_MATRIX_CI.items():
        block = _job_blocks(_workflow_text(filename))[Path(filename).stem]
        assert _job_name(block) == canonical_name
    blocks = _job_blocks(_workflow_text("test.yml"))
    for key, version in zip(("311", "312", "313"), TEST_LEGS, strict=True):
        assert _job_name(blocks[f"test-{key}"]) == f"test ({version})"


def test_job_level_if_never_uses_matrix_context() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        for job_id, block in _job_blocks(_workflow_text(filename)).items():
            for condition in _JOB_IF.findall(block):
                assert "matrix." not in condition, f"{filename} {job_id}: {condition}"


def test_health_heartbeat_stays_self_hosted_only() -> None:
    text = _workflow_text("runner-health.yml")
    assert "overflow-probe" not in text
    assert "check_runner_tooling.py" in text
    for job_id, block in _job_blocks(text).items():
        runs_on = _single_runs_on(block)
        assert runs_on.startswith("[self-hosted,")
        assert "ubuntu-24.04" not in runs_on
