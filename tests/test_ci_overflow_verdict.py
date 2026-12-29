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
