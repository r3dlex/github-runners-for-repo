"""Tests for the overflow queue watchdog."""

from tools.ci_overflow_watch import job_started, watch_job


def test_queued_job_is_not_started() -> None:
    assert job_started(None) is False
    assert job_started({"status": "queued"}) is False
    assert job_started({"status": "in_progress"}) is True
    assert job_started({"status": "completed"}) is True


def test_watch_fails_closed_when_the_job_never_starts() -> None:
    ticks = iter([0, 0, 601])
    code, message, result, executed = watch_job(
        "lint (gcp-x64-run overflow)",
        grace=600,
        poll=0,
        fetch=lambda *_a: [{"name": "lint (gcp-x64-run overflow)", "status": "queued"}],
        clock=lambda: next(ticks),
        sleep=lambda _s: None,
        env={"GITHUB_REPOSITORY": "r/r", "GITHUB_RUN_ID": "1", "GITHUB_TOKEN": "t"},
    )
    assert code == 1
    assert result == "failure"
    assert executed == ""
    assert "failing closed" in message


def test_watch_succeeds_when_the_job_completes() -> None:
    code, _message, result, executed = watch_job(
        "lint (gcp-x64-run overflow)",
        grace=600,
        poll=0,
        fetch=lambda *_a: [
            {
                "name": "lint (gcp-x64-run overflow)",
                "status": "completed",
                "conclusion": "success",
            }
        ],
        clock=lambda: 0,
        sleep=lambda _s: None,
        env={"GITHUB_REPOSITORY": "r/r", "GITHUB_RUN_ID": "1", "GITHUB_TOKEN": "t"},
    )
    assert code == 0
    assert result == "success"
    assert executed == "true"
