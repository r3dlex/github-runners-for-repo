"""The hybrid-lane contracts (issue #47) must not be broken by accident.

Each CI workflow runs three lanes — a self-hosted PRIMARY, a hosted
overflow PROBE, and the CANONICAL required check — and the safety of the
whole arrangement rests on a handful of textual invariants (see AGENTS.md,
"Hybrid lanes", and tools/ci_queue_probe.py):

- the probe watches the primary's LAST step — named or not: only its
  `success` proves the fleet served the leg, so a step after it would be
  invisible to the probe, and the canonical's conditions are inverted
  (`!= 'false'`) — a missing, failed or silent probe can only ever cost
  a hosted rerun of the work, never a vacuous green check;
- every canonical step after `Route` carries that inverted condition (an
  ungated step would run hosted even when the fleet served the leg), and
  the `--leg` keys, the probe's declared `outputs:` and the canonical's
  consumed outputs are the same set (a typo would resolve empty and
  silently rerun everything hosted);
- the canonical `needs` ONLY the probe (never the primary: a queued
  primary must not be able to wedge the required check) and runs
  `if: ${{ !cancelled() }}`, so a dead probe still cannot skip the
  required check (a skipped required check counts as successful);
- the probe and the canonical run on `ubuntu-24.04` — hosted-only, so
  they can never bounce back onto the self-hosted fleet — and the
  primary runs on `[self-hosted, Linux]` with `continue-on-error`, so a
  fleet failure never fails the run and nothing may trust the primary's
  job result (no `outputs:`, no `id: mark`).

The workflows are checked as text so this test needs no direct YAML parser
dependency (ARCH-006 checks the parsed YAML via `ctx.readYAML()`). The test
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
_STEP_START = re.compile(r"^      -(?: |$)", re.MULTILINE)
_IF_LINE = re.compile(r"^(?:      - if:|        if:) (.+)$", re.MULTILINE)
_JOB_IF = re.compile(r"^    if: (.+)$", re.MULTILINE)
_JOB_OUTPUTS = re.compile(r"^    outputs:", re.MULTILINE)
_JOB_CONTINUE_ON_ERROR = re.compile(r"^    continue-on-error: (.+)$", re.MULTILINE)
_JOB_TIMEOUT = re.compile(r"^    timeout-minutes: (.+)$", re.MULTILINE)
_JOB_PERMISSIONS = re.compile(r"^    permissions:\n((?:      .+\n)+)", re.MULTILINE)
_STEP_ID_MARK = re.compile(r"^(?:      - |        )id: mark$", re.MULTILINE)
_RUNS_ON = re.compile(r"^    runs-on: (.+)$", re.MULTILINE)
_NEEDS = re.compile(r"^    needs: (.+)$", re.MULTILINE)
_LEG_KEY = re.compile(r'--leg "([^=]+)=')
_PROBE_OUTPUT = re.compile(
    r"^      (overflow_[A-Za-z0-9_-]+): \$\{\{ steps\.queue\.outputs\.\1 \}\}$", re.MULTILINE
)
_CANONICAL_OUTPUT = re.compile(
    r"needs\._[A-Za-z0-9_-]+-overflow-probe\.outputs\.(overflow_[A-Za-z0-9_-]+)"
)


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


def _step_blocks(block: str) -> list[str]:
    """Split a job block into its step blocks, named or not.

    Steps start at exactly six spaces with a list dash. A step that has no
    `name:` (a bare `uses:`/`run:`) is still a step, and the probe's view
    of the primary ends at its last one.
    """
    lines = block.splitlines()
    starts = [index for index, line in enumerate(lines) if _STEP_START.match(line)]
    bounds = [*starts[1:], len(lines)]
    return ["\n".join(lines[start:end]) for start, end in zip(starts, bounds, strict=True)]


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
        assert _JOB_CONTINUE_ON_ERROR.findall(block) == ["true"], filename
        assert _job_name(block) == display_name, filename
        # Nothing may trust the primary's job result — the flag
        # `continue-on-error` produces reports success even when the work
        # failed, so the old `outputs:`/`id: mark` plumbing must stay gone.
        assert _JOB_OUTPUTS.search(block) is None, f"{filename}: primary publishes outputs"
        assert _STEP_ID_MARK.search(block) is None, (
            f"{filename}: primary still marks its own result"
        )

    test_primary = _job_blocks(_workflow_text("test.yml"))["_test-self-hosted"]
    assert _single_runs_on(test_primary) == "[self-hosted, Linux]", "test.yml"
    assert _JOB_CONTINUE_ON_ERROR.findall(test_primary) == ["true"], "test.yml"
    assert _job_name(test_primary) == "Test (self-hosted)", "test.yml"
    assert _JOB_OUTPUTS.search(test_primary) is None, "test.yml: primary publishes outputs"
    assert _STEP_ID_MARK.search(test_primary) is None, (
        "test.yml: primary still marks its own result"
    )


def test_probe_is_hosted_only_and_watches_the_primary_last_work_step() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
        base = Path(filename).stem
        blocks = _job_blocks(_workflow_text(filename))
        primary = blocks[f"_{base}-self-hosted"]
        probe = blocks[f"_{base}-overflow-probe"]
        assert _single_runs_on(probe) == "ubuntu-24.04", f"{filename}: probe is not hosted-only"
        assert _JOB_TIMEOUT.findall(probe) == ["40"], f"{filename}: probe watcher budget"
        perms_match = _JOB_PERMISSIONS.search(probe)
        assert perms_match is not None, f"{filename}: probe declares no permissions"
        perms_body = perms_match.group(1)
        for permission in ("contents: read", "actions: read"):
            assert re.search(rf"^      {re.escape(permission)}$", perms_body, re.MULTILINE), (
                f"{filename}: probe permissions lack {permission}"
            )
        assert _JOB_CONTINUE_ON_ERROR.search(probe) is None, (
            f"{filename}: the probe must never be absorbed"
        )

        step_match = re.search(r'--step "([^"]+)"', probe)
        assert step_match is not None, f"{filename}: probe has no --step"
        steps = _step_blocks(primary)
        assert steps, f"{filename}: primary has no steps"
        last_step = steps[-1].splitlines()[0]
        last_name = re.match(r"^      - name: (.+)$", last_step)
        assert last_name is not None and last_name.group(1).strip('"') == step_match.group(1), (
            f"{filename}: the probe watches '{step_match.group(1)}' but the primary's last "
            f"step is {last_step.strip()!r} — a step after the watched one is invisible "
            f"to the probe, and a failure in it would never reach the canonical"
        )

        leg_keys = _LEG_KEY.findall(probe)
        assert leg_keys, f"{filename}: probe has no --leg"
        assert len(set(leg_keys)) == len(leg_keys), f"{filename}: repeated --leg key"
        display_name = _job_name(primary)
        for leg_name in re.findall(r'--leg "[^=]+=([^"]+)"', probe):
            assert leg_name == display_name or leg_name.startswith(f"{display_name} ("), (
                f"{filename}: leg '{leg_name}' does not match the primary "
                f"display name '{display_name}'"
            )


def test_canonical_needs_only_the_probe_and_runs_unless_cancelled() -> None:
    for filename in [*NON_MATRIX_CI, "test.yml"]:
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
        assert _JOB_IF.findall(canonical) == ["${{ !cancelled() }}"], (
            f"{filename}: canonical must run on !cancelled(), not success() — a dead "
            f"probe must never skip the required check"
        )
        _assert_every_condition_is_exact(filename, base, canonical)
        _assert_every_step_after_route_is_gated(filename, canonical)


def _assert_every_condition_is_exact(filename: str, base: str, canonical: str) -> None:
    """Every step `if:` in the canonical block must use the exact inverted form.

    The inverted polarity is the safety pin: work steps run UNLESS the
    probe literally said `false`, so a missing or garbage probe output
    can only ever cost a hosted rerun — never a vacuous green check.
    Exact matching rejects wrappers like `false && ... != 'false'`.
    """
    conditions = _IF_LINE.findall(canonical)
    assert conditions, f"{filename}: canonical has no gated steps at all"
    probe_id = f"_{base}-overflow-probe"
    if filename == "test.yml":
        expected = f"needs.{probe_id}.outputs[format('overflow_{{0}}', matrix.key)] != 'false'"
        for condition in conditions:
            assert condition == expected, (
                f"{filename}: canonical condition '{condition}' != '{expected}'"
            )
        return
    pattern = re.compile(
        rf"needs\.{re.escape(probe_id)}\.outputs\.overflow_[A-Za-z0-9_-]+ != 'false'"
    )
    for condition in conditions:
        assert pattern.fullmatch(condition), (
            f"{filename}: canonical condition '{condition}' does not match exact inverted form "
            f"`needs.{probe_id}.outputs.overflow_<KEY> != 'false'`"
        )


def _assert_every_step_after_route_is_gated(filename: str, canonical: str) -> None:
    """Every canonical step after `Route` carries a condition.

    `Route` only echoes the probe's answer. Each later step is the work,
    and a step added without an `if:` would run hosted even when the fleet
    served the leg — the duplicate the whole arrangement exists to avoid.
    """
    steps = _step_blocks(canonical)
    assert steps and "- name: Route" in steps[0], f"{filename}: canonical must start with Route"
    for step in steps[1:]:
        assert _IF_LINE.search(step), (
            f"{filename}: ungated canonical step — runs hosted even when the fleet "
            f"served the leg:\n{step.splitlines()[0].strip()}"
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
    for key, version in zip(["311", "312", "313"], TEST_LEGS, strict=True):
        assert legs[key] == f"Test (self-hosted) ({version})", "test.yml leg name"
    # The canonical reports per matrix leg under the required contexts
    # "test (3.11)" etc.; there is no bare "test" check to require.
    assert _job_name(canonical) == "test (${{ matrix.python-version }})"
    for version in TEST_LEGS:
        assert f'python-version: "{version}"' in canonical, version
    # Each canonical leg is gated on its own probe output, addressed by the
    # matrix key — which must be exactly the probe's --leg key.
    matrix_keys = re.findall(r'^            key: "([^"]+)"$', canonical, re.MULTILINE)
    assert matrix_keys == ["311", "312", "313"], canonical
    address = "needs._test-overflow-probe.outputs[format('overflow_{0}', matrix.key)]"
    conditions = _IF_LINE.findall(canonical)
    assert conditions and all(condition == f"{address} != 'false'" for condition in conditions), (
        conditions
    )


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
        outputs = re.search(r"^    outputs:\n((?:      .+\n)+)", probe, re.MULTILINE)
        assert outputs is not None, f"{filename}: probe job publishes no outputs"

        # Declared == the keys the probe is asked to decide ...
        declared = [match.group(1) for match in _PROBE_OUTPUT.finditer(outputs.group(1))]
        assert sorted(declared) == sorted(f"overflow_{key}" for key in _LEG_KEY.findall(probe)), (
            f"{filename}: probe outputs {declared} do not match its --leg keys"
        )
        assert re.search(r"^      - name: Queue probe\n        id: queue$", probe, re.MULTILINE), (
            f"{filename}: the queue step has no id: queue"
        )

        # ... and, outside the matrix, == the keys the canonical consumes.
        if filename in NON_MATRIX_CI:
            consumed = set(_CANONICAL_OUTPUT.findall(_job_blocks(text)[base]))
            assert consumed == set(declared), (
                f"{filename}: canonical reads {sorted(consumed)} but the probe "
                f"declares {sorted(declared)} — an unmatched key resolves empty and "
                f"silently reruns the work hosted"
            )


def test_health_heartbeat_stays_self_hosted_only() -> None:
    """The fleet heartbeat must never overflow onto hosted machines.

    A hosted leg would report "served" for a tier that has no runner —
    the exact outage the heartbeat exists to catch.
    """
    text = _workflow_text("runner-health.yml")
    assert "overflow-probe" not in text
    blocks = _job_blocks(text)
    assert blocks, "runner-health.yml has no jobs"
    for job_id, block in blocks.items():
        runs_on = _single_runs_on(block)
        assert runs_on.startswith("[self-hosted,"), (
            f"runner-health.yml job {job_id} must stay self-hosted, got {runs_on!r}"
        )
        assert "ubuntu-24.04" not in runs_on, f"runner-health.yml job {job_id} uses ubuntu-24.04"
        assert "ubuntu-latest" not in runs_on, f"runner-health.yml job {job_id} uses ubuntu-latest"
