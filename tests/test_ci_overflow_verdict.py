"""Tests for the required-check verdict."""

from tools.ci_overflow_verdict import main, verdict


def test_fleet_served_passes_without_overflow() -> None:
    code, message = verdict(
        overflow="false",
        hosted_result="skipped",
        hosted_executed="",
        gcp_result="",
        gcp_executed="",
        vm_result="",
    )
    assert code == 0
    assert "fleet" in message


def test_missing_probe_answer_fails_closed() -> None:
    code, _message = verdict(
        overflow="",
        hosted_result="skipped",
        hosted_executed="",
        gcp_result="",
        gcp_executed="",
        vm_result="",
    )
    assert code == 1


def test_hosted_success_wins() -> None:
    code, message = verdict(
        overflow="true",
        hosted_result="success",
        hosted_executed="true",
        gcp_result="skipped",
        gcp_executed="",
        vm_result="skipped",
    )
    assert code == 0
    assert "hosted" in message


def test_hosted_execution_failure_is_not_overwritten_by_gcp() -> None:
    code, _message = verdict(
        overflow="true",
        hosted_result="failure",
        hosted_executed="true",
        gcp_result="success",
        gcp_executed="true",
        vm_result="skipped",
    )
    assert code == 1


def test_gcp_watch_timeout_fails_closed() -> None:
    code, message = verdict(
        overflow="true",
        hosted_result="failure",
        hosted_executed="",
        gcp_result="failure",
        gcp_executed="",
        vm_result="",
        gcp_watch="failure",
    )
    assert code == 1
    assert "Cloud Run" in message


def test_main_fleet_path() -> None:
    assert main(["--overflow", "false"]) == 0


def test_once_fails_closed_when_no_lane_served_the_leg() -> None:
    from tools.ci_overflow_verdict import decide_from_jobs

    decision = decide_from_jobs(
        [],
        primary="Lint (self-hosted)",
        step="Ruff format check",
        hosted_job="lint (hosted overflow)",
        gcp_job="lint (gcp-x64-run overflow)",
        vm_job="lint (gcp-x64-vm overflow)",
        grace_expired=True,
    )
    assert decision is None


def test_watch_passes_when_the_primary_step_succeeded() -> None:
    from tools.ci_overflow_verdict import decide_from_jobs

    jobs = [
        {
            "name": "Lint (self-hosted)",
            "status": "completed",
            "conclusion": "success",
            "steps": [
                {"name": "Ruff format check", "conclusion": "success", "status": "completed"}
            ],
        }
    ]
    decision = decide_from_jobs(
        jobs,
        primary="Lint (self-hosted)",
        step="Ruff format check",
        hosted_job="lint (hosted overflow)",
        gcp_job="lint (gcp-x64-run overflow)",
        vm_job="lint (gcp-x64-vm overflow)",
        grace_expired=False,
    )
    assert decision == (0, "fleet served the leg")


def test_watch_fails_a_real_hosted_failure() -> None:
    from tools.ci_overflow_verdict import decide_from_jobs

    jobs = [
        {
            "name": "Lint (self-hosted)",
            "status": "completed",
            "conclusion": "failure",
            "steps": [
                {"name": "Ruff format check", "conclusion": "failure", "status": "completed"}
            ],
        },
        {
            "name": "lint (hosted overflow)",
            "status": "completed",
            "conclusion": "failure",
            "steps": [
                {"name": "Hosted lane executed", "conclusion": "success", "status": "completed"}
            ],
        },
        {
            "name": "lint (gcp-x64-run overflow)",
            "status": "completed",
            "conclusion": "success",
            "steps": [],
        },
    ]
    decision = decide_from_jobs(
        jobs,
        primary="Lint (self-hosted)",
        step="Ruff format check",
        hosted_job="lint (hosted overflow)",
        gcp_job="lint (gcp-x64-run overflow)",
        vm_job="lint (gcp-x64-vm overflow)",
        grace_expired=True,
    )
    assert decision is not None and decision[0] == 1
