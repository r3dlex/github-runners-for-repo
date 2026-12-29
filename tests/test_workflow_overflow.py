"""The hybrid-lane contracts must not be broken by accident.

ARCH-009: the overflow probe runs on the self-hosted fleet so a healthy
fleet decides overflow without GitHub-hosted minutes. A hosted rescue
starts in parallel and decides only when the fleet probe cannot start.
The required check is skipped only when a probe literally said `false`.
Overflow work prefers GitHub-hosted, then Cloud Run (`gcp-x64-run`), then
the e2-micro (`gcp-x64-vm`).
"""

from __future__ import annotations

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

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


def _job_blocks(text: str) -> dict[str, str]:
    lines = text.splitlines()
    try:
        jobs_start = lines.index("jobs:") + 1
    except ValueError:
        return {}
    blocks: dict[str, str] = {}
    current: str | None = None
    start = 0
    for index in range(jobs_start, len(lines)):
        line = lines[index]
        match = _JOB_KEY.match(line)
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
    assert match is not None, "job block has no `name:`"
    return match.group(1).strip('"')


def _single_runs_on(block: str) -> str:
    matches = _RUNS_ON.findall(block)
    assert len(matches) == 1, f"expected exactly one runs-on, got {matches}"
    return matches[0]


def _overflow_job_ids(filename: str) -> list[str]:
    base = Path(filename).stem
    if filename == "test.yml":
        ids = [f"_{base}-self-hosted", f"_{base}-overflow-probe", f"_{base}-overflow-rescue"]
        for key in ("311", "312", "313"):
            ids.extend(
                [
                    f"_{base}-hosted-{key}",
                    f"_{base}-overflow-gcp-run-{key}",
                    f"_{base}-overflow-gcp-vm-{key}",
                    f"test-{key}",
                ]
            )
        return ids
    return [
        f"_{base}-self-hosted",
        f"_{base}-overflow-probe",
        f"_{base}-overflow-rescue",
        f"_{base}-hosted",
        f"_{base}-overflow-gcp-run",
        f"_{base}-overflow-gcp-vm",
        base,
    ]


def test_every_ci_workflow_has_the_overflow_lanes() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        blocks = _job_blocks(_workflow_text(filename))
        for job_id in _overflow_job_ids(filename):
            assert job_id in blocks, f"{filename}: missing {job_id}"


def test_primary_is_self_hosted_linux_and_never_fails_the_run() -> None:
    for filename, (display_name, _canonical) in NON_MATRIX_CI.items():
        block = _job_blocks(_workflow_text(filename))[f"_{Path(filename).stem}-self-hosted"]
        assert _single_runs_on(block) == "[self-hosted, Linux]", filename
        assert _JOB_CONTINUE_ON_ERROR.findall(block) == ["true"], filename
        assert _job_name(block) == display_name, filename
        assert _JOB_OUTPUTS.search(block) is None, f"{filename}: primary publishes outputs"
        assert _STEP_ID_MARK.search(block) is None, (
            f"{filename}: primary still marks its own result"
        )

    test_primary = _job_blocks(_workflow_text("test.yml"))["_test-self-hosted"]
    assert _single_runs_on(test_primary) == "[self-hosted, Linux]", "test.yml"
    assert _JOB_CONTINUE_ON_ERROR.findall(test_primary) == ["true"], "test.yml"


def test_probe_is_self_hosted_and_rescue_is_hosted() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        base = Path(filename).stem
        blocks = _job_blocks(_workflow_text(filename))
        probe = blocks[f"_{base}-overflow-probe"]
        rescue = blocks[f"_{base}-overflow-rescue"]
        assert _single_runs_on(probe) == "[self-hosted, Linux]", filename
        assert _single_runs_on(rescue) == "ubuntu-24.04", filename
        assert "tools/ci_queue_probe.py" in probe, filename
        assert "tools/ci_overflow_rescue.py" in rescue, filename
        assert "python3" in probe and "setup-python" in probe, filename
        assert _JOB_CONTINUE_ON_ERROR.search(probe) is None, filename
        assert _JOB_CONTINUE_ON_ERROR.search(rescue) is None, filename


def test_required_check_skips_only_when_a_probe_said_false() -> None:
    for filename, (_display, canonical_name) in NON_MATRIX_CI.items():
        base = Path(filename).stem
        canonical = _job_blocks(_workflow_text(filename))[base]
        assert _job_name(canonical) == canonical_name, filename
        condition = _JOB_IF.findall(canonical)
        assert condition, filename
        assert "always()" in condition[0] and "!cancelled()" in condition[0], filename
        assert "== 'false'" in condition[0], filename
        needs = _NEEDS.findall(canonical)[0]
        for dep in (
            f"_{base}-overflow-probe",
            f"_{base}-overflow-rescue",
            f"_{base}-hosted",
            f"_{base}-overflow-gcp-run",
            f"_{base}-overflow-gcp-vm",
        ):
            assert dep in needs, f"{filename}: canonical needs {dep}"
        assert "tools/ci_overflow_verdict.py" in canonical, filename

    blocks = _job_blocks(_workflow_text("test.yml"))
    for key, version in zip(("311", "312", "313"), TEST_LEGS, strict=True):
        canonical = blocks[f"test-{key}"]
        assert _job_name(canonical) == f"test ({version})"
        condition = _JOB_IF.findall(canonical)[0]
        assert "always()" in condition and "== 'false'" in condition
        assert "matrix." not in condition


def test_overflow_order_is_hosted_then_cloud_run_then_vm() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        base = Path(filename).stem
        blocks = _job_blocks(_workflow_text(filename))
        hosted_ids = (
            [f"_{base}-hosted-{key}" for key in ("311", "312", "313")]
            if filename == "test.yml"
            else [f"_{base}-hosted"]
        )
        gcp_ids = (
            [f"_{base}-overflow-gcp-run-{key}" for key in ("311", "312", "313")]
            if filename == "test.yml"
            else [f"_{base}-overflow-gcp-run"]
        )
        vm_ids = (
            [f"_{base}-overflow-gcp-vm-{key}" for key in ("311", "312", "313")]
            if filename == "test.yml"
            else [f"_{base}-overflow-gcp-vm"]
        )
        for job_id in hosted_ids:
            assert _single_runs_on(blocks[job_id]) == "ubuntu-24.04", filename
            assert "ubuntu-latest" not in _single_runs_on(blocks[job_id]), filename
        for job_id in gcp_ids:
            assert "gcp-x64-run" in _single_runs_on(blocks[job_id]), filename
        for job_id in vm_ids:
            assert "gcp-x64-vm" in _single_runs_on(blocks[job_id]), filename


def test_canonical_display_names_keep_the_required_contexts() -> None:
    for filename, (_display, canonical_name) in NON_MATRIX_CI.items():
        block = _job_blocks(_workflow_text(filename))[Path(filename).stem]
        assert _job_name(block) == canonical_name, filename
    blocks = _job_blocks(_workflow_text("test.yml"))
    for key, version in zip(("311", "312", "313"), TEST_LEGS, strict=True):
        assert _job_name(blocks[f"test-{key}"]) == f"test ({version})"


def test_job_level_if_never_uses_matrix_context() -> None:
    """GitHub rejects `matrix` in a job-level if: Unrecognized named-value."""
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        for job_id, block in _job_blocks(_workflow_text(filename)).items():
            for condition in _JOB_IF.findall(block):
                assert "matrix." not in condition, f"{filename} {job_id}: {condition}"


def test_health_heartbeat_stays_self_hosted_only() -> None:
    text = _workflow_text("runner-health.yml")
    assert "overflow-probe" not in text
    assert "check_runner_tooling.py" in text
    blocks = _job_blocks(text)
    assert blocks, "runner-health.yml has no jobs"
    for job_id, block in blocks.items():
        runs_on = _single_runs_on(block)
        assert runs_on.startswith("[self-hosted,"), (
            f"runner-health.yml job {job_id} must stay self-hosted, got {runs_on!r}"
        )
        assert "ubuntu-24.04" not in runs_on
        assert "ubuntu-latest" not in runs_on
