"""Tests for the overflow-lane aggregator."""

from tools.ci_overflow_verdict import main, verdict


def test_hosted_success_wins() -> None:
    code, message = verdict(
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
        hosted_result="failure",
        hosted_executed="true",
        gcp_result="success",
        gcp_executed="true",
        vm_result="skipped",
    )
    assert code == 1


def test_gcp_serves_when_hosted_could_not_execute() -> None:
    code, message = verdict(
        hosted_result="failure",
        hosted_executed="",
        gcp_result="success",
        gcp_executed="true",
        vm_result="skipped",
    )
    assert code == 0
    assert "Cloud Run" in message


def test_vm_is_last_resort() -> None:
    code, message = verdict(
        hosted_result="failure",
        hosted_executed="",
        gcp_result="failure",
        gcp_executed="",
        vm_result="success",
    )
    assert code == 0
    assert "e2-micro" in message


def test_main_fails_when_no_lane_served() -> None:
    assert (
        main(
            [
                "--hosted-result",
                "skipped",
                "--hosted-executed",
                "",
                "--gcp-result",
                "skipped",
                "--vm-result",
                "skipped",
            ]
        )
        == 1
    )
