"""Check that no runner tier is starved.

A starved tier cannot report on itself: its job never starts, so the
leg that would have reported the outage never runs. The legs that DID
get a runner therefore look at the OTHER tiers' jobs and report a tier
whose job is still waiting for a runner.

The check reads the CURRENT run, not the previous one. That is the
whole difference between a check that tells the operator something and
a check that cannot:

  - The previous run's conclusion is not evidence about this run.
    Reading it made the check self-sustaining: one tier's failure
    failed every leg (they share this step), every leg failed the next
    run, and the workflow stayed red forever. It was red for every one
    of the 102 runs before this fix (2026-10-31 .. 2026-11-28) - on a
    fleet that was healthy for most of that time.
  - A job that was CANCELLED before a runner took it is not evidence
    either: this workflow cancels its own previous run (its concurrency
    group has `cancel-in-progress: true`), so a cancelled job is the
    policy at work, not a starved pool.

The current run's job is the direct evidence: it is `queued` while the
tier has no runner for it and `in_progress` the moment one takes it.
Measured over the 300 dispatches of those 102 runs: 296 of them picked
a runner up within twelve seconds (median two, p95 four) and the four
that did not waited between 1129 and 20820 seconds, so a grace period
separates the two cleanly. The check waits out the grace before it
calls a tier starved, and returns as soon as every tier is served.

Usage:
    GITHUB_TOKEN=... GITHUB_REPOSITORY=owner/name GITHUB_RUN_ID=123 \\
        HEARTBEAT_TIERS=mac-arm64-primary,linux-arm64-standard,linux-x64 \\
        python tools/check_runner_tiers.py

The check needs Python 3.9 or newer and nothing else: the standard
library only, no third-party packages. The fleet's macOS runners ship
3.9.6, which is why the timestamp parser does not assume a recent
`fromisoformat`.

Exit codes:
    0  every tier was served (or there is no evidence either way)
    1  at least one tier is starved
    2  the check could not run (the API could not be read)

Trade-off: a tier whose pool is fully busy is reported as starved. The
check cannot tell "no runner exists" from "every runner is occupied" -
the runner inventory needs an organisation-admin token, which the
workflow's own `GITHUB_TOKEN` does not have (the inventory step reports
HTTP 403 for it). A pool that cannot take the heartbeat job within the
grace period cannot take anybody's job within it either, so the
verdict is the same one.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Sequence

API_ROOT = "https://api.github.com"

# How long a tier's job may wait for a runner before the tier is called
# starved. The healthy case on this fleet is picked up within four
# seconds; ninety seconds is more than twenty times that, and it is
# short enough that the heartbeat still says something useful.
DEFAULT_GRACE_SECONDS = 90

# How often the current run's jobs are re-read while waiting for a tier.
DEFAULT_POLL_SECONDS = 5


@dataclass(frozen=True)
class Job:
    """One job of the heartbeat workflow."""

    name: str
    status: str
    conclusion: str | None
    runner_name: str | None
    steps: int
    created_at: datetime | None

    @classmethod
    def from_api(cls, payload: dict) -> Job:
        return cls(
            name=str(payload.get("name", "")),
            status=str(payload.get("status", "")),
            conclusion=payload.get("conclusion"),
            runner_name=payload.get("runner_name") or None,
            steps=len(payload.get("steps") or []),
            created_at=parse_timestamp(payload.get("created_at")),
        )

    @property
    def picked_up(self) -> bool:
        """Whether a runner took this job.

        A job that ran a step was picked up. A job that carries a
        runner name was picked up even when it never ran a step: the
        runner took it and then lost it, which is the runner's problem
        and not the pool's. A job that is still running is picked up by
        definition.

        The empty runner name ALONE is not evidence of starvation - a
        job that ran its steps and reports no runner name is a job that
        was served. Both signals have to be missing.
        """
        return bool(self.runner_name) or self.steps > 0 or self.status == "in_progress"


@dataclass(frozen=True)
class Verdict:
    """What the check concluded about one tier."""

    tier: str
    state: str  # "healthy" | "waiting" | "starved" | "unknown"
    detail: str

    @property
    def starved(self) -> bool:
        return self.state == "starved"


def parse_timestamp(value: str | None) -> datetime | None:
    """Parse a GitHub API timestamp.

    `datetime.fromisoformat` did not understand the "Z" suffix before
    Python 3.11, and the fleet's system Python is not pinned to 3.11.

    A timestamp that is missing or unreadable is reported as `None`,
    not as the current time. It used to be replaced with "now", which
    made the wait un-timable: the job was re-stamped on every read, so
    it never looked older than the grace period, the tier never left
    the "waiting" state, and the check spun forever.
    """
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def job_name_for_tier(tier: str) -> str:
    """The name the heartbeat gives the job that probes `tier`."""
    return f"heartbeat ({tier})"


def evaluate(
    tiers: Sequence[str],
    jobs: Sequence[Job],
    now: datetime,
    grace_seconds: int = DEFAULT_GRACE_SECONDS,
) -> list[Verdict]:
    """Say what the run's jobs say about every tier."""
    by_name = {job.name: job for job in jobs}
    verdicts: list[Verdict] = []
    for tier in tiers:
        job = by_name.get(job_name_for_tier(tier))
        if job is None:
            verdicts.append(Verdict(tier, "unknown", "the run has no job for this tier"))
            continue
        if job.picked_up:
            served_by = job.runner_name or "a runner"
            verdicts.append(Verdict(tier, "healthy", f"served by {served_by}"))
            continue
        waited = None if job.created_at is None else int((now - job.created_at).total_seconds())
        if job.status == "queued":
            if waited is None:
                # The API did not say when the job was created, so the
                # wait cannot be timed here. The check still waits out
                # the grace period and calls the tier starved if nobody
                # picks the job up in the meantime - an untimed job
                # that nobody took is still a job nobody took.
                verdicts.append(
                    Verdict(
                        tier,
                        "waiting",
                        "the job is queued and the API did not say when it was created",
                    )
                )
                continue
            if waited >= grace_seconds:
                verdicts.append(
                    Verdict(
                        tier,
                        "starved",
                        f"the job has been waiting {waited}s for a runner",
                    )
                )
            else:
                verdicts.append(
                    Verdict(
                        tier,
                        "waiting",
                        f"the job has been waiting {waited}s for a runner",
                    )
                )
            continue
        if job.conclusion == "cancelled":
            verdicts.append(
                Verdict(tier, "unknown", "the run was cancelled before the job started")
            )
            continue
        if job.conclusion == "skipped":
            # The leg never ran, so it is not evidence about the pool.
            # Reporting it as starved is the same failure as reading the
            # previous run: the check goes red for something that is not
            # an outage.
            verdicts.append(Verdict(tier, "unknown", "the leg was skipped, so it says nothing"))
            continue
        if job.conclusion == "success":
            # The job ran, so the tier was served. The API stops
            # reporting the runner name and the steps for a job that
            # finished long ago, so a success with neither of them still
            # has to read as a served tier.
            verdicts.append(Verdict(tier, "healthy", "the job completed"))
            continue
        verdicts.append(
            Verdict(
                tier,
                "starved",
                f"the job ended ({job.conclusion or job.status}) without a runner",
            )
        )
    return verdicts


def wait_for_tiers(
    tiers: Sequence[str],
    fetch: Callable[[], Sequence[Job]],
    grace_seconds: int = DEFAULT_GRACE_SECONDS,
    poll_seconds: int = DEFAULT_POLL_SECONDS,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] | None = None,
) -> list[Verdict]:
    """Wait until every tier is served, or until the grace period is over.

    The wait is the point of the check: a tier whose job has just been
    created has not had a chance to be picked up yet, and calling that
    starved would report the fleet as broken every single time it was
    healthy. The check returns as soon as every tier is served, so the
    healthy case costs one API read.

    The wait is bounded by a wall-clock deadline, not by the job's
    timestamp and not by the poll count alone. A job whose `created_at`
    the API did not report, or reported in a shape that cannot be
    parsed, has no age to measure, and a wait measured against the
    job's age never ends. The deadline is read once, before the loop,
    off a monotonic clock: the grace period plus one poll. Each API
    read carries its own timeout, so a slow read can push the wait past
    the grace by at most one call - the wait stays well inside the
    workflow's job timeout instead of hanging until the job is killed.
    The poll count remains as a secondary bound, so a clock that
    stands still still cannot loop forever.
    """
    max_polls = max(1, math.ceil(grace_seconds / poll_seconds)) if poll_seconds > 0 else 1
    clock = monotonic if monotonic is not None else time.monotonic
    deadline = clock() + grace_seconds + poll_seconds
    polls = 0
    while True:
        jobs = fetch()
        verdicts = evaluate(tiers, jobs, now(), grace_seconds)
        if not any(verdict.state == "waiting" for verdict in verdicts):
            return verdicts
        if polls >= max_polls or clock() >= deadline:
            # The grace period is over - by the poll count or by the
            # wall-clock deadline, whichever came first - and the tier
            # is still waiting. A tier that nobody picked up for the
            # whole grace period is starved, whatever the API could or
            # could not say about how long the job has been waiting.
            return [
                Verdict(
                    verdict.tier,
                    "starved",
                    f"no runner took the job within {grace_seconds}s",
                )
                if verdict.state == "waiting"
                else verdict
                for verdict in verdicts
            ]
        polls += 1
        sleep(poll_seconds)


def _api_get(path: str, token: str, timeout: float = 30.0) -> dict:
    request = urllib.request.Request(
        f"{API_ROOT}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def fetch_jobs(run_id: str, repo: str, token: str) -> list[Job]:
    """Read the jobs of one run."""
    payload = _api_get(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", token)
    return [Job.from_api(job) for job in payload.get("jobs", [])]


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="owner/name of the repository (or set GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--run-id",
        default=os.environ.get("GITHUB_RUN_ID", ""),
        help="the run to inspect (or set GITHUB_RUN_ID)",
    )
    parser.add_argument(
        "--tiers",
        default=os.environ.get("HEARTBEAT_TIERS", ""),
        help="comma-separated tier names (or set HEARTBEAT_TIERS)",
    )
    parser.add_argument(
        "--grace-seconds",
        type=int,
        default=int(os.environ.get("HEARTBEAT_GRACE_SECONDS", DEFAULT_GRACE_SECONDS)),
        help="how long a tier's job may wait for a runner",
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=int(os.environ.get("HEARTBEAT_POLL_SECONDS", DEFAULT_POLL_SECONDS)),
        help="how often the run's jobs are re-read while waiting",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    tiers = [tier.strip() for tier in args.tiers.split(",") if tier.strip()]
    if not tiers:
        print("no tiers to check", file=sys.stderr)
        return 2
    if not args.repo or not args.run_id:
        print("GITHUB_REPOSITORY and GITHUB_RUN_ID are required", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("GITHUB_TOKEN is required", file=sys.stderr)
        return 2

    def fetch() -> list[Job]:
        return fetch_jobs(args.run_id, args.repo, token)

    try:
        verdicts = wait_for_tiers(
            tiers,
            fetch,
            grace_seconds=args.grace_seconds,
            poll_seconds=args.poll_seconds,
        )
    except (urllib.error.URLError, OSError, ValueError) as error:
        print(f"::error::could not read the run's jobs: {error}", file=sys.stderr)
        return 2

    problems: list[str] = []
    for verdict in verdicts:
        print(f"tier {verdict.tier}: {verdict.state} ({verdict.detail})")
        if verdict.starved:
            problems.append(f"{verdict.tier}: {verdict.detail}")
    if problems:
        print(f"::error::Starved tiers: {'; '.join(problems)}", file=sys.stderr)
        return 1
    print("All tiers served.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
