#!/usr/bin/env python3
"""Hosted rescue for a self-hosted overflow probe.

The fleet probe (`tools/ci_queue_probe.py`) now runs on `[self-hosted, Linux]`
so a healthy fleet decides overflow without spending GitHub-hosted minutes.
A starved fleet cannot start that probe, so this rescue job starts on
`ubuntu-24.04` in parallel and answers one question: did the fleet probe
itself get a runner?

- fleet probe started or completed within `--grace` -> rescue exits 0 and
  writes no `overflow_*` outputs; the canonical reads the fleet probe.
- fleet probe still queued / unseen when `--grace` ends -> rescue runs the
  same queue probe the fleet job would have run and publishes the decisions.
- jobs API unreachable past the grace -> same takeover path (fail closed).

The rescue always exits 0. It never prints secret values.

Usage (from the rescue job):

    python3 tools/ci_overflow_rescue.py \\
      --probe-job "lint (overflow-probe)" \\
      --step "Ruff format check" \\
      --leg "lint=Lint (self-hosted)"
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.ci_queue_probe import (  # noqa: E402
    DEFAULT_GRACE_SECONDS,
    DEFAULT_POLL_SECONDS,
    JobsApiUnreachable,
    Leg,
    _fetch_run_jobs_with_retries,
    _find_leg,
    _parse_leg,
    _write_outputs,
    run_probe,
)

_STARTED_OR_DONE = frozenset({"in_progress", "completed"})


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "If the self-hosted overflow probe cannot start, decide overflow "
            "from this hosted rescue job."
        )
    )
    parser.add_argument(
        "--probe-job",
        required=True,
        help="exact display name of the self-hosted overflow-probe job",
    )
    parser.add_argument(
        "--step",
        required=True,
        help="exact name of the primary's LAST work step",
    )
    parser.add_argument(
        "--leg",
        action="append",
        type=_parse_leg,
        required=True,
        metavar="KEY=DISPLAY NAME",
        help="a primary leg to watch, repeatable",
    )
    parser.add_argument(
        "--grace",
        type=int,
        default=DEFAULT_GRACE_SECONDS,
        help="seconds to wait for the fleet probe to start (default %(default)s)",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help="seconds between polls (default %(default)s)",
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.poll) or args.poll <= 0:
        parser.error("--poll must be a finite number > 0")
    if args.grace < 0:
        parser.error("--grace must be >= 0")
    keys = [leg.key for leg in args.leg]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        parser.error(f"--leg KEY must be unique; repeated: {', '.join(repeated)}")
    if not args.probe_job.strip():
        parser.error("--probe-job must be non-empty")
    return args


def fleet_probe_started(job: dict | None) -> bool:
    """True when the fleet probe has been taken by a runner or has finished."""
    if job is None:
        return False
    return str(job.get("status", "queued")) in _STARTED_OR_DONE


def wait_for_fleet_probe(
    probe_job_name: str,
    *,
    grace: int,
    poll: float,
    fetch=None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if the fleet probe started within grace; False otherwise.

    Never raises: an unreachable API is treated as "the fleet probe was not
    seen starting", which is the fail-closed rescue path.
    """
    env = env if env is not None else os.environ
    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    token = env.get("GITHUB_TOKEN", "")
    if not repo or not run_id or not token:
        print("::warning::run identity missing — hosted rescue takes over")
        return False

    deadline = clock() + grace
    while True:
        try:
            jobs = (
                fetch(repo, run_id, token)
                if fetch is not None
                else _fetch_run_jobs_with_retries(
                    repo, run_id, token, deadline=deadline, clock=clock, sleep=sleep
                )
            )
        except (JobsApiUnreachable, Exception) as error:  # rescue never fails
            print(f"::warning::jobs fetch raised, treating as an API outage: {error}")
            jobs = None
        if jobs is not None and fleet_probe_started(_find_leg(jobs, probe_job_name)):
            print(f"fleet probe '{probe_job_name}' started — rescue stands down")
            return True
        now = clock()
        if now >= deadline:
            print(
                f"fleet probe '{probe_job_name}' did not start within {grace}s — "
                "hosted rescue decides overflow"
            )
            return False
        sleep(min(poll, max(0.0, deadline - now)))


def run_rescue(
    args: argparse.Namespace,
    legs: list[Leg],
    *,
    fetch=None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    env: Mapping[str, str] | None = None,
    probe_runner=None,
) -> dict[str, str] | None:
    """Stand down when the fleet probe started; otherwise decide overflow.

    Returns None when the fleet probe started (no outputs). Returns the
    overflow decision map when the rescue itself ran the queue probe.
    """
    started = wait_for_fleet_probe(
        args.probe_job,
        grace=args.grace,
        poll=args.poll,
        fetch=fetch,
        clock=clock,
        sleep=sleep,
        env=env,
    )
    if started:
        return None
    runner = probe_runner if probe_runner is not None else run_probe
    probe_args = argparse.Namespace(
        step=args.step,
        leg=legs,
        grace=args.grace,
        watch=1800,
        poll=args.poll,
    )
    return runner(probe_args, legs, fetch=fetch, clock=clock, sleep=sleep, env=env)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    decisions = run_rescue(args, args.leg)
    if decisions is not None:
        _write_outputs(decisions)
    return 0


if __name__ == "__main__":
    sys.exit(main())
