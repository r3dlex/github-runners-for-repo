"""The hybrid-lane contracts (issue #47) must not be broken by accident.

Each CI workflow runs three lanes — a self-hosted PRIMARY, a hosted
overflow PROBE, and the CANONICAL required check — and the safety of the
whole arrangement rests on a handful of textual invariants (see AGENTS.md,
"Hybrid lanes", and tools/ci_queue_probe.py):

- the probe watches the primary's LAST work step: only its `success`
  proves the fleet served the leg, so the canonical's conditions are
  inverted (`!= 'false'`) — a missing, failed or silent probe can only
  ever cost a hosted rerun of the work, never a vacuous green check;
- the canonical `needs` ONLY the probe (never the primary: a queued
  primary must not be able to wedge the required check) and runs
  `if: ${{ !cancelled() }}`, so a dead probe still cannot skip the
  required check (a skipped required check counts as successful);
- the probe and the canonical run on `ubuntu-24.04` — hosted-only, so
  they can never bounce back onto the self-hosted fleet — and the
  primary runs on `[self-hosted, Linux]` with `continue-on-error`, so a
  fleet failure never fails the run and nothing may trust the primary's
  job result (no `outputs:`, no `id: mark`).

The workflows are checked as text — the repository has no YAML parser
among its dependencies and one is not worth adding for this. The test
slices each file into its job blocks by the two-space job keys, so it
stays readable while still failing loud when an invariant is dropped.
"""

from __future__ import annotations

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# Workflow file -> (primary display name, canonical required display name).
# The canonical names are the branch-protection required contexts; the
# workflow rewrite must not change them (docs/branch-protection.md lists
# the live list).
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

# test.yml is the matrix workflow: the probe watches one leg per Python
# version, and each canonical leg reports under its own required context
# ("test (3.11)", "test (3.12)", "test (3.13)" — there is no bare "test").
TEST_LEGS = ["3.11", "3.12", "3.13"]

_JOB_KEY = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_-]*):$", re.MULTILINE)
_JOB_NAME = re.compile(r"^    name: (.+)$", re.MULTILINE)
_STEP_NAME = re.compile(r"^      - name: (.+)$", re.MULTILINE)
_IF_LINE = re.compile(r"^ {6,8}(?:- )?if: (.+)$", re.MULTILINE)
_RUNS_ON = re.compile(r"^    runs-on: (.+)$", re.MULTILINE)
_NEEDS = re.compile(r"^    needs: (.+)$", re.MULTILINE)


def _workflow_text(filename: str) -> str:
    return (WORKFLOWS / filename).read_text()


def _job_blocks(text: str) -> dict[str, str]:
    """Slice a workflow file into its job blocks, keyed by job id.

    Job keys sit at exactly two spaces; every other `name:`-ish line in
    these files sits at a different depth, so the indent-anchored regexes
    never confuse the workflow-level `name:` or the step names with job
    keys.
    """
    lines = text.splitlines()
    blocks: dict[str, str] = {}
    current: str | None = None
    start = 0
    for index, line in enumerate(lines):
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


def _step_names(block: str) -> list[str]:
    return [match.group(1) for match in _STEP_NAME.finditer(block)]


def _job_name(block: str) -> str:
    match = _JOB_NAME.search(block)
    assert match is not None, "job block has no `name:`"
    return match.group(1).strip('"')


def _single_runs_on(block: str) -> str:
    matches = _RUNS_ON.findall(block)
    assert len(matches) == 1, f"expected exactly one runs-on, got {matches}"
    return matches[0]


def test_every_ci_workflow_has_the_three_lanes() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        text = _workflow_text(filename)
        base = Path(filename).stem
        blocks = _job_blocks(text)
        assert f"_{base}-self-hosted" in blocks, f"{filename}: primary lane missing"
        assert f"_{base}-overflow-probe" in blocks, f"{filename}: probe lane missing"
        assert base in blocks, f"{filename}: canonical lane missing"


def test_primary_is_self_hosted_linux_and_never_fails_the_run() -> None:
    for filename, (display_name, _canonical) in NON_MATRIX_CI.items():
        block = _job_blocks(_workflow_text(filename))[f"_{Path(filename).stem}-self-hosted"]
        assert _single_runs_on(block) == "[self-hosted, Linux]", filename
        assert "continue-on-error: true" in block, filename
        assert _job_name(block) == display_name, filename
        # Nothing may trust the primary's job result — the flag
        # `continue-on-error` produces reports success even when the work
        # failed, so the old `outputs:`/`id: mark` plumbing must stay gone.
        assert "outputs:" not in block, f"{filename}: primary publishes outputs"
        assert "id: mark" not in block, f"{filename}: primary still marks its own result"

    test_primary = _job_blocks(_workflow_text("test.yml"))["_test-self-hosted"]
    assert _single_runs_on(test_primary) == "[self-hosted, Linux]", "test.yml"
    assert "continue-on-error: true" in test_primary, "test.yml"
    assert _job_name(test_primary) == "Test (self-hosted)", "test.yml"
    assert "outputs:" not in test_primary, "test.yml: primary publishes outputs"


def test_probe_is_hosted_only_and_watches_the_primary_last_work_step() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        base = Path(filename).stem
        blocks = _job_blocks(_workflow_text(filename))
        primary = blocks[f"_{base}-self-hosted"]
        probe = blocks[f"_{base}-overflow-probe"]
        assert _single_runs_on(probe) == "ubuntu-24.04", f"{filename}: probe is not hosted-only"
        assert "timeout-minutes: 35" in probe, f"{filename}: probe watcher budget"
        for permission in ("contents: read", "actions: read"):
            assert permission in probe, f"{filename}: probe permissions lack {permission}"

        last_step = _step_names(primary)[-1]
        step_match = re.search(r'--step "([^"]+)"', probe)
        assert step_match is not None, f"{filename}: probe has no --step"
        assert step_match.group(1) == last_step, (
            f"{filename}: probe watches '{step_match.group(1)}', "
            f"but the primary's last work step is '{last_step}'"
        )

        leg_matches = re.findall(r'--leg "([^=]+)=([^"]+)"', probe)
        assert leg_matches, f"{filename}: probe has no --leg"
        display_name = _job_name(primary)
        for _key, leg_name in leg_matches:
            assert leg_name == display_name or leg_name.startswith(f"{display_name} ("), (
                f"{filename}: leg '{leg_name}' does not match the primary "
                f"display name '{display_name}'"
            )


def test_canonical_needs_only_the_probe_and_runs_unless_cancelled() -> None:
    for filename in NON_MATRIX_CI:
        base = Path(filename).stem
        blocks = _job_blocks(_workflow_text(filename))
        canonical = blocks[base]
        assert _single_runs_on(canonical) == "ubuntu-24.04", (
            f"{filename}: canonical must stay hosted"
        )
        needs = _NEEDS.findall(canonical)
        assert needs == [f"_{base}-overflow-probe"], (
            f"{filename}: canonical needs {needs}; it must depend on the probe alone "
            f"(a `needs` on the primary lets a queued primary wedge the required check)"
        )
        assert "if: ${{ !cancelled() }}" in canonical, (
            f"{filename}: canonical must run on !cancelled(), not success() — a dead "
            f"probe must never skip the required check"
        )
        _assert_every_condition_is_inverted(filename, canonical)

    canonical = _job_blocks(_workflow_text("test.yml"))["test"]
    assert _single_runs_on(canonical) == "ubuntu-24.04", "test.yml: canonical must stay hosted"
    assert _NEEDS.findall(canonical) == ["_test-overflow-probe"], "test.yml: canonical needs"
    assert "if: ${{ !cancelled() }}" in canonical, "test.yml: canonical must run on !cancelled()"
    _assert_every_condition_is_inverted("test.yml", canonical)


def _assert_every_condition_is_inverted(filename: str, canonical: str) -> None:
    """Every `if:` in the canonical block must gate on `!= 'false'`.

    The inverted polarity is the safety pin: work steps run UNLESS the
    probe literally said `false`, so a missing or garbage probe output
    can only ever cost a hosted rerun — never a vacuous green check.
    """
    conditions = _IF_LINE.findall(canonical)
    assert conditions, f"{filename}: canonical has no gated steps at all"
    for condition in conditions:
        assert "!= 'false'" in condition, (
            f"{filename}: canonical condition '{condition}' is not inverted — "
            f"a condition that skips work without the probe saying 'false' "
            f"would let a dead probe produce a vacuous green check"
        )


def test_canonical_display_names_keep_the_required_contexts() -> None:
    for filename, (_display, canonical_name) in NON_MATRIX_CI.items():
        block = _job_blocks(_workflow_text(filename))[Path(filename).stem]
        assert _job_name(block) == canonical_name, filename


def test_test_matrix_legs_and_required_contexts() -> None:
    text = _workflow_text("test.yml")
    blocks = _job_blocks(text)
    probe = blocks["_test-overflow-probe"]
    canonical = blocks["test"]

    legs = dict(re.findall(r'--leg "([^=]+)=([^"]+)"', probe))
    assert sorted(legs) == ["311", "312", "313"]
    for key, version in zip(["311", "312", "313"], TEST_LEGS):
        assert legs[key] == f"Test (self-hosted) ({version})", "test.yml leg name"
    # The canonical reports per matrix leg under the required contexts
    # "test (3.11)" etc.; there is no bare "test" check to require.
    assert _job_name(canonical) == "test (${{ matrix.python-version }})"
    for version in TEST_LEGS:
        assert f'python-version: "{version}"' in canonical, version


def test_probe_job_publishes_the_overflow_outputs() -> None:
    """Every `needs.*.outputs.overflow_*` reference must actually resolve.

    The probe writes `overflow_<key>=<value>` into `$GITHUB_OUTPUT` — a
    STEP output. The probe job must map each one as a job `outputs:`
    entry (and the step must carry `id: queue`), otherwise
    `needs.*.outputs.overflow_*` resolves to the empty string,
    `'' != 'false'` is true, and the canonical reruns the whole work
    hosted even when the fleet served the leg. Observed live on PR #49:
    the probe decided `false`, the canonical ran everything anyway.
    """
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        text = _workflow_text(filename)
        base = Path(filename).stem
        probe = _job_blocks(text)[f"_{base}-overflow-probe"]
        keys = ["311", "312", "313"] if filename == "test.yml" else [base]
        outputs = re.search(r"^    outputs:\n((?:      .+\n)+)", probe, re.MULTILINE)
        assert outputs is not None, f"{filename}: probe job publishes no outputs"
        for key in keys:
            mapping = "      overflow_%s: ${{ steps.queue.outputs.overflow_%s }}" % (
                key,
                key,
            )
            assert mapping in outputs.group(1), (
                f"{filename}: job output overflow_{key} is not mapped to the queue step"
            )
        assert re.search(r"^      - name: Queue probe\n        id: queue$", probe, re.MULTILINE), (
            f"{filename}: the queue step has no id: queue"
        )


def test_health_heartbeat_stays_self_hosted_only() -> None:
    """The fleet heartbeat must never overflow onto hosted machines.

    A hosted leg would report "served" for a tier that has no runner —
    the exact outage the heartbeat exists to catch.
    """
    text = _workflow_text("runner-health.yml")
    assert "overflow-probe" not in text
    assert "ubuntu-24.04" not in text
