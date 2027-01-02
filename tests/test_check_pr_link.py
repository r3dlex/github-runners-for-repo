"""Unit tests for tools/check_pr_link.py — AC-5 and AC-21 behavior."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import yaml

from tools.check_pr_link import check, find_issue_number

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_PR_LINK_SCRIPT = REPO_ROOT / "tools" / "check_pr_link.py"
PR_ISSUE_LINK_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-issue-link.yml"


def _step_index(
    steps: list[dict],
    *,
    uses: str | None = None,
    run: str | None = None,
    step_id: str | None = None,
) -> int:
    return next(
        index
        for index, step in enumerate(steps)
        if (uses is None or step.get("uses") == uses)
        and (run is None or step.get("run") == run)
        and (step_id is None or step.get("id") == step_id)
    )


class TestFindIssueNumber:
    def test_closes_keyword(self):
        assert find_issue_number("Closes #42") == 42

    def test_fixes_keyword(self):
        assert find_issue_number("Fixes #7") == 7

    def test_resolves_keyword(self):
        assert find_issue_number("Resolves #99") == 99

    def test_no_keyword(self):
        assert find_issue_number("Just a body, no closing keyword.") is None

    def test_keyword_with_trailing_punct(self):
        # The regex requires the digit run to end; trailing punctuation is fine.
        assert find_issue_number("Closes #42.") == 42

    def test_empty_body(self):
        assert find_issue_number("") is None

    def test_case_insensitive(self):
        assert find_issue_number("closes #5") == 5

    def test_multiline_body(self):
        body = "## Summary\n\nFix the bug.\n\nCloses #123"
        assert find_issue_number(body) == 123

    def test_ignores_issue_link_without_keyword(self):
        # `See #42` is not a closing keyword.
        assert find_issue_number("See #42") is None


class TestCheck:
    def test_no_closing_keyword_fails(self):
        code, _ = check("no closing keyword here", "open")
        assert code == 1

    def test_open_issue_passes(self):
        code, msg = check("Closes #1", "open")
        assert code == 0
        assert "open" in msg

    def test_closed_issue_fails(self):
        code, _ = check("Closes #1", "closed")
        assert code == 1

    def test_missing_state_fails(self):
        code, _ = check("Closes #1", None)
        assert code == 1

    def test_invalid_state_fails(self):
        code, _ = check("Closes #1", "weird")
        assert code == 1


def test_docstring_contains_ac21_phrases():
    """AC-21: the script's docstring MUST contain all three required phrases."""
    import tools.check_pr_link as mod

    doc = mod.__doc__ or ""
    assert "current issue state, not state at PR-open time" in doc
    assert "valid at open time" in doc
    assert re.search(r"current.*state at job run time", doc) is not None


def test_check_pr_link_runs_stdlib_only_without_site_packages() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            str(CHECK_PR_LINK_SCRIPT),
            "--pr-body",
            "Closes #42",
            "--issue-state",
            "open",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "referenced issue #42 is open" in result.stdout


def test_pr_issue_link_workflow_uses_stdlib_without_pip_install() -> None:
    workflow_text = PR_ISSUE_LINK_WORKFLOW.read_text()
    assert "pip install" not in workflow_text
    assert "-m pip" not in workflow_text
    workflow = yaml.safe_load(workflow_text)
    state_steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
        if step.get("id") == "state"
    ]
    assert len(state_steps) == 4


def test_pr_issue_link_self_hosted_jobs_use_uv_python() -> None:
    workflow = yaml.safe_load(PR_ISSUE_LINK_WORKFLOW.read_text())
    for job_id in (
        "_pr-issue-link-self-hosted",
        "_pr-issue-link-overflow-gcp-run",
        "_pr-issue-link-overflow-gcp-vm",
    ):
        steps = workflow["jobs"][job_id]["steps"]
        uses = [step.get("uses") for step in steps]
        runs = [step.get("run", "") for step in steps]
        assert not any((use or "").startswith("actions/setup-python@") for use in uses)
        assert "astral-sh/setup-uv@v4" in uses
        assert "uv python install 3.12" in runs
        assert "uv sync --frozen --python 3.12" in runs
        assert "uv run python tools/check_pr_link.py" in runs
        setup_index = _step_index(steps, uses="astral-sh/setup-uv@v4")
        install_index = _step_index(steps, run="uv python install 3.12")
        sync_index = _step_index(steps, run="uv sync --frozen --python 3.12")
        state_index = _step_index(steps, step_id="state")
        check_index = _step_index(steps, run="uv run python tools/check_pr_link.py")
        assert setup_index < install_index < sync_index < state_index < check_index
        assert "uv run python - <<'PY' > /tmp/issue_state.txt" in steps[state_index]["run"]


def test_pr_issue_link_hosted_job_preserves_direct_python() -> None:
    workflow = yaml.safe_load(PR_ISSUE_LINK_WORKFLOW.read_text())
    steps = workflow["jobs"]["_pr-issue-link-hosted"]["steps"]
    setup_index = _step_index(steps, uses="actions/setup-python@v5")
    state_index = _step_index(steps, step_id="state")
    check_index = _step_index(steps, run="python tools/check_pr_link.py")
    assert setup_index < state_index < check_index
    state = steps[state_index]
    assert "python - <<'PY' > /tmp/issue_state.txt" in state["run"]
    assert "uv run python" not in state["run"]


def test_self_hosted_setup_python_requires_interpreter_guard() -> None:
    """Self-hosted setup-python is allowed only behind interpreter detection."""
    guard = "steps.interpreter.outputs.present == 'false'"
    offenders = []
    workflow_dir = REPO_ROOT / ".github" / "workflows"
    paths = sorted([*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")])
    for path in paths:
        workflow = yaml.safe_load(path.read_text())
        for job_id, job in (workflow.get("jobs") or {}).items():
            runs_on = job.get("runs-on") or []
            if isinstance(runs_on, str):
                runs_on = [runs_on]
            if "self-hosted" not in runs_on:
                continue
            for step in job.get("steps") or []:
                uses = step.get("uses") or ""
                if not uses.startswith("actions/setup-python@"):
                    continue
                if step.get("if") != guard:
                    offenders.append(f"{path.name}:{job_id}")
    assert offenders == []
