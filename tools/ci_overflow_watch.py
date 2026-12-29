#!/usr/bin/env python3
"""Bound a queued overflow job so a missing runner cannot wedge the check.

GitHub's `timeout-minutes` clock starts only when a job starts. A job whose
`runs-on` labels match no runner stays `queued` forever. This watcher polls
the current run and fails closed when the named overflow job has not started
within `--grace` seconds.

It never cancels the queued job: GitHub offers no per-job cancel here. The
required check depends on this watcher, not on the overflow job, so the
required check can fail instead of waiting forever.

Usage:
    python3 tools/ci_overflow_watch.py \\
      --job "lint (gcp-x64-run overflow)" \\
      --grace 600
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
    JobsApiUnreachable,
    _fetch_run_jobs_with_retries,
    _find_leg,
)

DEFAULT_GRACE_SECONDS = 600
DEFAULT_POLL_SECONDS = 10
DEFAULT_COMPLETE_SECONDS = 2400
_STARTED_OR_DONE = frozenset({"in_progress", "completed"})


def job_started(job: dict | None) -> bool:
    if job is None:
        return False
    return str(job.get("status", "queued")) in _STARTED_OR_DONE


def _write_outputs(result: str, executed: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    lines = [f"result={result}", f"executed={executed}"]
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            for line in lines:
                stream.write(line + "\n")
    for line in lines:
        print(line)


def watch_job(
    job_name: str,
    *,
    grace: int,
    poll: float,
    complete: int = DEFAULT_COMPLETE_SECONDS,
    fetch=None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str, str]:
    env = env if env is not None else os.environ
    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    token = env.get("GITHUB_TOKEN", "")
    if not repo or not run_id or not token:
        return 1, "run identity missing — overflow watch fails closed", "failure", ""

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
        except (JobsApiUnreachable, Exception) as error:
            print(f"::warning::jobs fetch raised: {error}")
            jobs = None
        job = _find_leg(jobs, job_name) if jobs is not None else None
        if job_started(job):
            complete_deadline = clock() + complete
            while True:
                status = str((job or {}).get("status", ""))
                if status == "completed":
                    conclusion = str((job or {}).get("conclusion") or "failure")
                    executed = "true" if conclusion in {"success", "failure"} else ""
                    code = 0 if conclusion == "success" else 1
                    return (
                        code,
                        f"overflow job '{job_name}' completed ({conclusion})",
                        conclusion,
                        executed,
                    )
                if clock() >= complete_deadline:
                    return (
                        1,
                        f"overflow job '{job_name}' started but did not finish in time",
                        "failure",
                        "true",
                    )
                sleep(poll)
                try:
                    jobs = (
                        fetch(repo, run_id, token)
                        if fetch is not None
                        else _fetch_run_jobs_with_retries(
                            repo,
                            run_id,
                            token,
                            deadline=complete_deadline,
                            clock=clock,
                            sleep=sleep,
                        )
                    )
                except (JobsApiUnreachable, Exception) as error:
                    print(f"::warning::jobs fetch raised: {error}")
                    jobs = None
                job = _find_leg(jobs, job_name) if jobs is not None else job
        now = clock()
        if now >= deadline:
            status = "unseen" if job is None else str(job.get("status", "queued"))
            return (
                1,
                (
                    f"overflow job '{job_name}' still {status} after {grace}s — "
                    "failing closed so the required check cannot hang"
                ),
                "failure",
                "",
            )
        sleep(min(poll, max(0.0, deadline - now)))


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fail closed if an overflow job never starts.")
    parser.add_argument("--job", required=True, help="exact display name of the overflow job")
    parser.add_argument("--grace", type=int, default=DEFAULT_GRACE_SECONDS)
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_SECONDS)
    args = parser.parse_args(argv)
    if args.grace < 0:
        parser.error("--grace must be >= 0")
    if not math.isfinite(args.poll) or args.poll <= 0:
        parser.error("--poll must be a finite number > 0")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    code, message, result, executed = watch_job(args.job, grace=args.grace, poll=args.poll)
    print(message)
    _write_outputs(result, executed)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
