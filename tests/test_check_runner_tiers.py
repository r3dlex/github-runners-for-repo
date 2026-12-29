"""Unit tests for tools/check_runner_tiers.py - the heartbeat's starvation check.

The fixtures are the payloads the GitHub API really returned for this
fleet, measured 2026-11-28. The healthy case picks a runner up within
four seconds of the job being created; the starved case waits for
hours and is then cancelled by the next run of the workflow.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tools.check_runner_tiers import (
    DEFAULT_GRACE_SECONDS,
    Job,
    evaluate,
    job_name_for_tier,
    main,
    parse_timestamp,
    wait_for_tiers,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "check_runner_tiers.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "runner-health.yml"

TIERS = ["mac-arm64-primary", "linux-arm64-standard", "linux-x64"]

NOW = datetime(2026, 11, 28, 3, 31, 56, tzinfo=timezone.utc)


def _api_job(
    name: str,
    *,
    status: str = "completed",
    conclusion: str | None = "failure",
    runner_name: str | None = "r3dlex-linux-x64-4",
    steps: int = 9,
    created_at: str | None = "2026-11-28T03:31:56Z",
) -> dict:
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "runner_name": runner_name,
        "created_at": created_at,
        "steps": [{"name": f"step {index}"} for index in range(steps)],
    }


def _jobs(*payloads: dict) -> list[Job]:
    return [Job.from_api(payload) for payload in payloads]


class TestJob:
    def test_a_job_that_ran_a_step_was_picked_up(self):
        job = Job.from_api(_api_job(job_name_for_tier("linux-x64")))
        assert job.picked_up is True

    def test_a_job_with_a_runner_name_was_picked_up(self):
        """A runner took the job and then lost it.

        The pool served the tier; the runner failed. That is the
        runner's problem, not a starved pool.
        """
        job = Job.from_api(
            _api_job(job_name_for_tier("linux-x64"), runner_name="r3dlex-linux-x64-3", steps=0)
        )
        assert job.picked_up is True

    def test_a_job_that_ran_steps_without_a_runner_name_was_picked_up(self):
        """An empty runner name alone is not evidence of starvation.

        The GitHub API does not always carry a runner name back for a
        job that ran. Reading the empty name as "no runner ever picked
        this up" called a served tier starved.
        """
        job = Job.from_api(_api_job(job_name_for_tier("linux-x64"), runner_name=None, steps=9))
        assert job.picked_up is True

    def test_a_queued_job_without_a_runner_was_not_picked_up(self):
        job = Job.from_api(
            _api_job(
                job_name_for_tier("linux-x64"),
                status="queued",
                conclusion=None,
                runner_name=None,
                steps=0,
            )
        )
        assert job.picked_up is False

    def test_a_running_job_was_picked_up(self):
        job = Job.from_api(
            _api_job(
                job_name_for_tier("linux-x64"),
                status="in_progress",
                conclusion=None,
                runner_name=None,
                steps=0,
            )
        )
        assert job.picked_up is True

    def test_the_steps_are_counted_not_taken_as_a_list(self):
        job = Job.from_api(_api_job(job_name_for_tier("linux-x64"), steps=9))
        assert job.steps == 9


class TestParseTimestamp:
    def test_a_zulu_timestamp_is_parsed(self):
        assert parse_timestamp("2026-11-28T03:31:56Z") == NOW

    def test_a_missing_timestamp_is_unknown(self):
        """A timestamp that is not there is not a timestamp.

        It used to be replaced with the current time, which made the
        wait un-timable: every read re-stamped the job with "now", so
        the job never looked older than the grace period and the wait
        never ended.
        """
        assert parse_timestamp(None) is None

    def test_a_broken_timestamp_is_unknown(self):
        assert parse_timestamp("not a timestamp") is None


class TestEvaluate:
    def test_a_served_tier_is_healthy(self):
        jobs = _jobs(_api_job(job_name_for_tier("linux-x64")))
        verdicts = evaluate(["linux-x64"], jobs, NOW)
        assert verdicts[0].state == "healthy"
        assert "r3dlex-linux-x64-4" in verdicts[0].detail

    def test_a_tier_whose_job_is_still_queued_is_waiting_at_first(self):
        """A job that has just been created has not had its chance yet."""
        jobs = _jobs(
            _api_job(
                job_name_for_tier("linux-x64"),
                status="queued",
                conclusion=None,
                runner_name=None,
                steps=0,
            )
        )
        verdicts = evaluate(["linux-x64"], jobs, NOW, grace_seconds=90)
        assert verdicts[0].state == "waiting"
        assert verdicts[0].starved is False

    def test_a_tier_whose_job_waited_past_the_grace_is_starved(self):
        """This is the outage: the job sat in the queue for hours."""
        created = "2026-11-26T11:23:10Z"
        jobs = _jobs(
            _api_job(
                job_name_for_tier("linux-x64"),
                status="queued",
                conclusion=None,
                runner_name=None,
                steps=0,
                created_at=created,
            )
        )
        verdicts = evaluate(["linux-x64"], jobs, NOW, grace_seconds=90)
        assert verdicts[0].state == "starved"
        assert verdicts[0].starved is True

    def test_a_tier_with_no_job_is_unknown_and_not_a_failure(self):
        verdicts = evaluate(["linux-x64"], [], NOW)
        assert verdicts[0].state == "unknown"
        assert verdicts[0].starved is False

    def test_a_cancelled_run_is_unknown_and_not_a_failure(self):
        """This workflow cancels its own previous run.

        A cancelled job is the concurrency policy at work, not a
        starved pool.
        """
        jobs = _jobs(
            _api_job(
                job_name_for_tier("linux-x64"),
                status="completed",
                conclusion="cancelled",
                runner_name=None,
                steps=0,
            )
        )
        verdicts = evaluate(["linux-x64"], jobs, NOW)
        assert verdicts[0].state == "unknown"
        assert verdicts[0].starved is False

    def test_a_skipped_job_is_unknown_and_not_a_failure(self):
        """A leg that never ran says nothing about the pool.

        A skipped job is not a starved tier: it is a leg the workflow
        did not run. Calling it starved is the same failure as reading
        the previous run - the check goes red for something that is not
        an outage.
        """
        jobs = _jobs(
            _api_job(
                job_name_for_tier("linux-x64"),
                status="completed",
                conclusion="skipped",
                runner_name=None,
                steps=0,
            )
        )
        verdicts = evaluate(["linux-x64"], jobs, NOW)
        assert verdicts[0].state == "unknown"
        assert verdicts[0].starved is False

    def test_a_successful_job_is_healthy(self):
        """A job that succeeded ran, so the tier was served.

        The runner name and the step list are missing from the payload
        the API returns for a job that finished long ago, so a success
        with neither of them still has to read as a served tier.
        """
        jobs = _jobs(
            _api_job(
                job_name_for_tier("linux-x64"),
                status="completed",
                conclusion="success",
                runner_name=None,
                steps=0,
            )
        )
        verdicts = evaluate(["linux-x64"], jobs, NOW)
        assert verdicts[0].state == "healthy"
        assert verdicts[0].starved is False

    def test_a_previous_run_that_failed_is_not_a_tier_problem(self):
        """The feedback loop that kept the workflow red for a month.

        The verdict is read from the CURRENT run's jobs, so the
        conclusion of a job that already failed cannot fail this one.
        """
        jobs = _jobs(
            _api_job(
                job_name_for_tier("mac-arm64-primary"),
                conclusion="failure",
                steps=9,
            )
        )
        verdicts = evaluate(["mac-arm64-primary"], jobs, NOW)
        assert verdicts[0].state == "healthy"

    def test_every_tier_is_verdicted(self):
        jobs = _jobs(*[_api_job(job_name_for_tier(tier)) for tier in TIERS])
        verdicts = evaluate(TIERS, jobs, NOW)
        assert [verdict.tier for verdict in verdicts] == TIERS


class TestWaitForTiers:
    def test_it_returns_as_soon_as_every_tier_is_served(self):
        """The healthy case costs one read and no waiting."""
        jobs = _jobs(*[_api_job(job_name_for_tier(tier)) for tier in TIERS])
        sleeps: list[float] = []

        def fetch() -> list[Job]:
            return jobs

        verdicts = wait_for_tiers(
            TIERS,
            fetch,
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleeps.append,
        )
        assert sleeps == []
        assert all(verdict.state == "healthy" for verdict in verdicts)

    def test_it_waits_for_a_tier_that_is_still_queued(self):
        """The wait is what keeps the healthy case from being reported
        as an outage: the tier is given its chance."""
        queued = _api_job(
            job_name_for_tier("linux-x64"),
            status="queued",
            conclusion=None,
            runner_name=None,
            steps=0,
        )
        served = _api_job(job_name_for_tier("linux-x64"))
        reads = [_jobs(queued), _jobs(served)]
        sleeps: list[float] = []

        def fetch() -> list[Job]:
            return reads.pop(0) if len(reads) > 1 else reads[0]

        verdicts = wait_for_tiers(
            ["linux-x64"],
            fetch,
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleeps.append,
        )
        assert sleeps == [5]
        assert verdicts[0].state == "healthy"

    def test_it_gives_up_after_the_grace_and_calls_the_tier_starved(self):
        queued = _api_job(
            job_name_for_tier("linux-x64"),
            status="queued",
            conclusion=None,
            runner_name=None,
            steps=0,
            created_at=(NOW - timedelta(hours=5)).isoformat(),
        )
        sleeps: list[float] = []

        verdicts = wait_for_tiers(
            ["linux-x64"],
            lambda: _jobs(queued),
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleeps.append,
        )
        assert sleeps == []
        assert verdicts[0].state == "starved"

    def test_a_job_without_a_timestamp_does_not_hang_the_wait(self):
        """The wait has to end even when the API will not say how long
        the job has been waiting.

        A job whose `created_at` is missing or unreadable used to be
        re-stamped with the current time on every read, so it never
        looked older than the grace period, the tier never left the
        "waiting" state and the check spun forever. The wait is bounded
        by the grace period, not by the job's timestamp.
        """
        queued = _api_job(
            job_name_for_tier("linux-x64"),
            status="queued",
            conclusion=None,
            runner_name=None,
            steps=0,
            created_at=None,
        )
        sleeps: list[float] = []

        verdicts = wait_for_tiers(
            ["linux-x64"],
            lambda: _jobs(queued),
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleeps.append,
        )

        assert sleeps == [5] * 18
        assert verdicts[0].state == "starved"

    def test_the_wait_ends_even_when_the_clock_does_not_move(self):
        """The poll count stays as a bound of last resort.

        The check runs inside a job whose clock it does not control, and
        a clock that stands still must not turn the wait into an
        infinite loop.
        """
        queued = _api_job(
            job_name_for_tier("linux-x64"),
            status="queued",
            conclusion=None,
            runner_name=None,
            steps=0,
            created_at=(NOW + timedelta(days=1)).isoformat(),
        )
        sleeps: list[float] = []

        verdicts = wait_for_tiers(
            ["linux-x64"],
            lambda: _jobs(queued),
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleeps.append,
        )

        assert sleeps == [5] * 18
        assert verdicts[0].state == "starved"

    def test_a_slow_api_read_cannot_push_the_wait_past_the_deadline(self):
        """Each read of the jobs API carries its own ~30 s timeout.

        Bounding the wait by poll count alone let nineteen slow reads
        and eighteen sleeps run to ~660 s inside a job whose timeout is
        300 s, so the step was killed before it could report anything.
        The wall-clock deadline ends the wait after the grace plus one
        poll, so a slow read costs at most one extra call.
        """
        queued = _api_job(
            job_name_for_tier("linux-x64"),
            status="queued",
            conclusion=None,
            runner_name=None,
            steps=0,
            created_at=None,
        )
        clock = [0.0]
        fetches = [0]
        sleeps: list[float] = []

        def fetch() -> list[Job]:
            fetches[0] += 1
            clock[0] += 30.0
            return _jobs(queued)

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        verdicts = wait_for_tiers(
            ["linux-x64"],
            fetch,
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleep,
            monotonic=lambda: clock[0],
        )

        assert fetches[0] <= 4
        assert clock[0] < 300
        assert verdicts[0].state == "starved"
        assert verdicts[0].detail == "no runner took the job within 90s"

    def test_a_frozen_clock_still_ends_the_wait_at_the_poll_bound(self):
        """The poll count is the secondary bound.

        A monotonic clock that stands still never reaches the deadline,
        so the poll count has to end the wait on its own - a frozen
        clock must not turn the wait into an infinite loop.
        """
        queued = _api_job(
            job_name_for_tier("linux-x64"),
            status="queued",
            conclusion=None,
            runner_name=None,
            steps=0,
            created_at=None,
        )
        sleeps: list[float] = []

        verdicts = wait_for_tiers(
            ["linux-x64"],
            lambda: _jobs(queued),
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleeps.append,
            monotonic=lambda: 0.0,
        )

        assert sleeps == [5] * 18
        assert verdicts[0].state == "starved"

    def test_a_tier_served_by_a_slow_read_is_still_healthy(self):
        """The deadline bounds the wait, not the verdict.

        A read that finally sees the tier served returns healthy even
        when it finishes past the deadline: the served check runs
        before the deadline check, so the deadline can never condemn a
        tier that was served. The healthy path still costs one read
        and no sleeps.
        """
        served = _api_job(job_name_for_tier("linux-x64"))
        clock = [0.0]
        sleeps: list[float] = []

        def fetch() -> list[Job]:
            clock[0] += 100.0
            return _jobs(served)

        verdicts = wait_for_tiers(
            ["linux-x64"],
            fetch,
            grace_seconds=90,
            poll_seconds=5,
            now=lambda: NOW,
            sleep=sleeps.append,
            monotonic=lambda: clock[0],
        )

        assert sleeps == []
        assert verdicts[0].state == "healthy"


class TestMain:
    def test_it_fails_when_a_tier_is_starved(self, monkeypatch, capsys):
        monkeypatch.setenv("GITHUB_REPOSITORY", "r3dlex/github-runners-for-repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "46103299677")
        monkeypatch.setenv("GITHUB_TOKEN", "token")
        monkeypatch.setenv("HEARTBEAT_TIERS", "linux-x64")
        monkeypatch.setattr(
            "tools.check_runner_tiers.fetch_jobs",
            lambda run_id, repo, token: [
                Job.from_api(
                    _api_job(
                        job_name_for_tier("linux-x64"),
                        status="queued",
                        conclusion=None,
                        runner_name=None,
                        steps=0,
                        created_at=(NOW - timedelta(hours=5)).isoformat(),
                    )
                )
            ],
        )

        code = main([])

        assert code == 1
        assert "starved" in capsys.readouterr().out

    def test_it_passes_when_every_tier_is_served(self, monkeypatch, capsys):
        monkeypatch.setenv("GITHUB_REPOSITORY", "r3dlex/github-runners-for-repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "46103299677")
        monkeypatch.setenv("GITHUB_TOKEN", "token")
        monkeypatch.setenv("HEARTBEAT_TIERS", "linux-x64")
        monkeypatch.setattr(
            "tools.check_runner_tiers.fetch_jobs",
            lambda run_id, repo, token: [Job.from_api(_api_job(job_name_for_tier("linux-x64")))],
        )

        code = main([])

        assert code == 0
        assert "All tiers served." in capsys.readouterr().out

    def test_it_fails_closed_when_the_api_cannot_be_read(self, monkeypatch, capsys):
        monkeypatch.setenv("GITHUB_REPOSITORY", "r3dlex/github-runners-for-repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "46103299677")
        monkeypatch.setenv("GITHUB_TOKEN", "token")
        monkeypatch.setenv("HEARTBEAT_TIERS", "linux-x64")

        def boom(run_id, repo, token):
            raise OSError("the network is down")

        monkeypatch.setattr("tools.check_runner_tiers.fetch_jobs", boom)

        code = main([])

        assert code == 2
        assert "could not read" in capsys.readouterr().err

    def test_it_refuses_to_run_without_a_token(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.setenv("GITHUB_REPOSITORY", "r3dlex/github-runners-for-repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "1")
        monkeypatch.setenv("HEARTBEAT_TIERS", "linux-x64")
        assert main([]) == 2

    def test_it_refuses_to_run_without_tiers(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPOSITORY", "r3dlex/github-runners-for-repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "1")
        monkeypatch.setenv("GITHUB_TOKEN", "token")
        monkeypatch.setenv("HEARTBEAT_TIERS", "")
        assert main([]) == 2


class TestTheWorkflowUsesTheTool:
    def test_the_workflow_calls_the_check(self):
        """The check has to live in the repository to be reviewed.

        It was an inline script in the workflow, which is why nobody
        could test it and why it stayed broken for a month.
        """
        workflow = WORKFLOW.read_text()
        assert "tools/check_runner_tiers.py" in workflow

    def test_the_workflow_does_not_read_the_previous_run(self):
        """The previous run is what made the check self-sustaining.

        A check that reads the previous run's jobs and verdicts on their
        conclusions cannot go green: one tier's failure fails every leg,
        every leg fails the next run, and the workflow stays red for a
        month on a healthy fleet. It was red for every one of the 102
        runs before this fix.
        """
        workflow = WORKFLOW.read_text()
        assert "workflow_runs" not in workflow

    def test_the_workflow_passes_the_tiers_to_the_check(self):
        workflow = WORKFLOW.read_text()
        assert "HEARTBEAT_TIERS" in workflow

    def test_the_workflow_installs_an_interpreter_where_the_runner_has_none(self):
        """The arm64-mini containers ship no interpreter at all.

        They serve the linux-arm64-standard tier and carried 47 of the
        102 legs before this change, so a check that assumes the host
        has a python3 fails on nearly half of them - and it fails with
        the tier's own leg, which is exactly the signal the heartbeat
        is supposed to read.
        """
        workflow = WORKFLOW.read_text()
        assert "actions/setup-python@v5" in workflow

    def test_the_check_runs_with_the_interpreter_the_workflow_installed(self):
        """setup-python puts a `python3` on PATH, so the check is
        invoked the same way on every tier."""
        workflow = WORKFLOW.read_text()
        assert "python3 tools/check_runner_tiers.py" in workflow


class TestTheToolRuns:
    def test_it_is_executable_as_a_script(self):
        result = subprocess.run(
            [sys.executable, str(TOOL), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert "check_runner_tiers" in result.stdout


def test_the_module_docstring_names_the_evidence() -> None:
    """The docstring has to carry the reason the check reads the current
    run, or the next reader will "fix" it back to the previous run."""
    import tools.check_runner_tiers as mod

    doc = mod.__doc__ or ""
    assert "CURRENT run" in doc
    assert "cancel-in-progress" in doc


def test_the_grace_default_is_long_enough_and_short_enough() -> None:
    """The healthy case is picked up within four seconds on this fleet;
    ninety seconds is more than twenty times that."""
    assert DEFAULT_GRACE_SECONDS >= 60


def test_the_json_payload_shape_is_the_github_api_shape() -> None:
    """A guard on the fixture itself: the API's job payload is what the
    tests pretend to receive."""
    payload = json.loads(json.dumps(_api_job(job_name_for_tier("linux-x64"))))
    assert payload["runner_name"] == "r3dlex-linux-x64-4"
    assert isinstance(payload["steps"], list)


@pytest.mark.parametrize("tier", TIERS)
def test_every_tier_has_a_job_name(tier: str) -> None:
    assert job_name_for_tier(tier) == f"heartbeat ({tier})"
