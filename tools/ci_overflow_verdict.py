#!/usr/bin/env python3
"""Decide a required check from the fleet primary and overflow lanes.

The required check always runs and does not need the overflow probe. The
primary's last work step is the served marker: if that step concluded
success, the fleet served the leg. Otherwise the check waits for an
overflow lane. GitHub-hosted is first, then Cloud Run, then the e2-micro.
A real hosted failure is never overwritten by a later GCP rerun. If
neither the fleet nor an overflow lane serves the leg before the deadline,
the check fails closed.

Usage:
    python3 tools/ci_overflow_verdict.py \\
      --primary "Lint (self-hosted)" --step "Ruff format check" \\
      --hosted-job "lint (hosted overflow)" \\
      --gcp-job "lint (gcp-x64-run overflow)" \\
      --vm-job "lint (gcp-x64-vm overflow)"
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

_PROBE_PATH = Path(__file__).resolve().with_name("ci_queue_probe.py")
_PROBE_SPEC = importlib.util.spec_from_file_location("ci_queue_probe", _PROBE_PATH)
if _PROBE_SPEC is None or _PROBE_SPEC.loader is None:
    raise RuntimeError(f"cannot load {_PROBE_PATH}")
probe = importlib.util.module_from_spec(_PROBE_SPEC)
_PROBE_SPEC.loader.exec_module(probe)

# After the fleet grace, overflow still needs time to start and run:
# hosted work, two GCP start bounds, and two GCP work windows.
DEFAULT_OVERFLOW_BUDGET_SECONDS = 110 * 60
DEFAULT_POLL_SECONDS = 10
HOSTED_EXECUTED_STEP = "Hosted lane executed"
OVERFLOW_EXECUTED_STEP = "Overflow lane executed"


def verdict(
    *,
    overflow: str,
    hosted_result: str,
    hosted_executed: str,
    gcp_result: str,
    gcp_executed: str,
    vm_result: str,
    gcp_watch: str = "",
    vm_watch: str = "",
) -> tuple[int, str]:
    overflow = (overflow or "").strip().lower()
    hosted_result = (hosted_result or "").strip().lower()
    hosted_executed = (hosted_executed or "").strip().lower()
    gcp_result = (gcp_result or "").strip().lower()
    gcp_executed = (gcp_executed or "").strip().lower()
    vm_result = (vm_result or "").strip().lower()
    gcp_watch = (gcp_watch or "").strip().lower()
    vm_watch = (vm_watch or "").strip().lower()

    if overflow == "false":
        return 0, "fleet served the leg"
    if overflow != "true":
        return 1, "overflow probe did not prove the fleet served the leg"

    if hosted_result == "success":
        return 0, "hosted overflow served the leg"
    if hosted_executed == "true":
        return 1, "hosted overflow executed and failed"
    if gcp_watch == "failure":
        return 1, "Cloud Run overflow did not start in time"
    if gcp_result == "success":
        return 0, "Cloud Run overflow served the leg"
    if gcp_executed == "true":
        return 1, "Cloud Run overflow executed and failed"
    if vm_watch == "failure":
        return 1, "e2-micro overflow did not start in time"
    if vm_result == "success":
        return 0, "e2-micro overflow served the leg"
    return 1, "no overflow lane served the leg"


def _step_succeeded(job: dict | None, step_name: str) -> bool:
    if job is None:
        return False
    for step in job.get("steps") or []:
        if step.get("name") == step_name and step.get("conclusion") == "success":
            return True
    return False


def _job_conclusion(job: dict | None) -> str:
    if job is None:
        return ""
    return str(job.get("conclusion") or "").strip().lower()


def decide_from_jobs(
    jobs: list[dict] | None,
    *,
    primary: str,
    step: str,
    hosted_job: str,
    gcp_job: str,
    vm_job: str,
    grace_expired: bool,
) -> tuple[int, str] | None:
    """Return a verdict, or None while the leg is still undecided."""
    del grace_expired  # the caller's deadline is the fail-closed bound
    if jobs is None:
        return None

    primary_job = probe._find_leg(jobs, primary)
    if primary_job is not None and probe._watched_step_conclusion(primary_job, step) == "success":
        return 0, "fleet served the leg"

    hosted = probe._find_leg(jobs, hosted_job)
    gcp = probe._find_leg(jobs, gcp_job)
    vm = probe._find_leg(jobs, vm_job)
    hosted_result = _job_conclusion(hosted)
    gcp_result = _job_conclusion(gcp)
    vm_result = _job_conclusion(vm)

    if hosted_result == "success":
        return 0, "hosted overflow served the leg"
    if _step_succeeded(hosted, HOSTED_EXECUTED_STEP) and hosted_result == "failure":
        return 1, "hosted overflow executed and failed"
    if gcp_result == "success":
        return 0, "Cloud Run overflow served the leg"
    if _step_succeeded(gcp, OVERFLOW_EXECUTED_STEP) and gcp_result == "failure":
        return 1, "Cloud Run overflow executed and failed"
    if vm_result == "success":
        return 0, "e2-micro overflow served the leg"
    if _step_succeeded(vm, OVERFLOW_EXECUTED_STEP) and vm_result == "failure":
        return 1, "e2-micro overflow executed and failed"
    return None


def watch_verdict(
    args: argparse.Namespace,
    *,
    fetch: Callable[[str, str, str], list[dict]] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Poll until the fleet or an overflow lane serves the leg, or fail closed."""
    env = env if env is not None else os.environ
    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    token = env.get("GITHUB_TOKEN", "")
    if not repo or not run_id or not token:
        return 1, "run identity missing; required check fails closed"

    start = clock()
    grace_at = start + args.grace
    deadline = grace_at + args.watch + args.overflow_budget
    fetch_jobs = fetch if fetch is not None else probe._fetch_run_jobs
    while True:
        try:
            jobs = fetch_jobs(repo, run_id, token)
        except Exception as error:  # noqa: BLE001 — fail closed after the grace
            print(f"::warning::jobs fetch failed: {error}")
            jobs = None
        now = clock()
        decision = decide_from_jobs(
            jobs,
            primary=args.primary,
            step=args.step,
            hosted_job=args.hosted_job,
            gcp_job=args.gcp_job,
            vm_job=args.vm_job,
            grace_expired=now >= grace_at,
        )
        if decision is not None:
            return decision
        if now >= deadline:
            return 1, "neither the fleet nor an overflow lane served the leg before the deadline"
        sleep(min(args.poll, max(0.0, deadline - clock())))


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Decide a required check after overflow.")
    parser.add_argument("--overflow", default="")
    parser.add_argument("--hosted-result", default="")
    parser.add_argument("--hosted-executed", default="")
    parser.add_argument("--gcp-result", default="")
    parser.add_argument("--gcp-executed", default="")
    parser.add_argument("--vm-result", default="")
    parser.add_argument("--gcp-watch", default="")
    parser.add_argument("--vm-watch", default="")
    parser.add_argument("--primary", default="")
    parser.add_argument("--step", default="")
    parser.add_argument("--hosted-job", default="")
    parser.add_argument("--gcp-job", default="")
    parser.add_argument("--vm-job", default="")
    parser.add_argument("--grace", type=int, default=None)
    parser.add_argument("--watch", type=int, default=probe.DEFAULT_WATCH_SECONDS)
    parser.add_argument("--overflow-budget", type=int, default=DEFAULT_OVERFLOW_BUDGET_SECONDS)
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument(
        "--once",
        action="store_true",
        help="read the jobs API once; the required check uses this after its needs finish",
    )
    args = parser.parse_args(argv)
    if args.grace is None:
        args.grace = probe.default_grace_seconds()
    if args.grace < 0 or args.watch < 0 or args.overflow_budget < 0:
        parser.error("grace, watch, and overflow budget must be >= 0")
    return args


def decide_once(
    args: argparse.Namespace,
    *,
    fetch=None,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Read the finished run once. The required check does not poll."""
    env = env if env is not None else os.environ
    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    token = env.get("GITHUB_TOKEN", "")
    if not repo or not run_id or not token:
        return 1, "run identity missing; required check fails closed"
    fetch_jobs = fetch if fetch is not None else probe._fetch_run_jobs
    try:
        jobs = fetch_jobs(repo, run_id, token)
    except Exception as error:  # noqa: BLE001 — fail closed
        return 1, f"jobs API unreachable: {error}"
    decision = decide_from_jobs(
        jobs,
        primary=args.primary,
        step=args.step,
        hosted_job=args.hosted_job,
        gcp_job=args.gcp_job,
        vm_job=args.vm_job,
        grace_expired=True,
    )
    if decision is not None:
        return decision
    return 1, "neither the fleet nor an overflow lane served the leg"


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.primary:
        if not args.step or not args.hosted_job or not args.gcp_job or not args.vm_job:
            print("watch mode needs --step, --hosted-job, --gcp-job, and --vm-job", file=sys.stderr)
            return 2
        code, message = decide_once(args) if args.once else watch_verdict(args)
    else:
        code, message = verdict(
            overflow=args.overflow,
            hosted_result=args.hosted_result,
            hosted_executed=args.hosted_executed,
            gcp_result=args.gcp_result,
            gcp_executed=args.gcp_executed,
            vm_result=args.vm_result,
            gcp_watch=args.gcp_watch,
            vm_watch=args.vm_watch,
        )
    stream = sys.stdout if code == 0 else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
