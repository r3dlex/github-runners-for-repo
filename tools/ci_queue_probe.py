#!/usr/bin/env python3
"""Queue probe for the CI's self-hosted-first overflow lanes.

GitHub's scheduler picks at random among the runners that match a job's
`runs-on` labels; there is no "prefer self-hosted" switch. The CI therefore
runs three execution lanes plus an independent canonical required-check
verdict (see AGENTS.md, "Hybrid lanes"; ARCH-006 and ARCH-009):

- the PRIMARY on `[self-hosted, Linux]` — the whole Linux fleet, preferred;
- a fleet PROBE (this script) that starts in parallel with the primary and
  watches each primary leg through the run's own jobs API;
- overflow work on GitHub-hosted, then Cloud Run (`gcp-x64-run`), then the
  e2-micro (`gcp-x64-vm`), only when this probe did not say the fleet served
  the leg.

The CANONICAL required check always runs on `[self-hosted, Linux]` after
the primary and overflow jobs finish. It does not need this probe and
reports its verdict with `tools/ci_overflow_verdict.py`.

A healthy fleet path boots no GitHub-hosted job. `ubuntu-24.04` remains
hosted-only and is used only for overflow work.

For each primary leg — matched by its exact display name, for example
`Test (self-hosted) (3.11)` — the probe answers one question per leg: how
did the fleet serve it?

- still unstarted (`queued`, `waiting`,
  `requested`, `pending`, etc.) after
  `--grace` seconds (default 900)          -> overflow takes over:
  `overflow_<KEY>=true`; the fleet could not serve the leg in time.
- watched work step concluded `success`   -> the fleet PROVED the leg:
  `overflow_<KEY>=false`; overflow work is skipped and the independent
  canonical verdict reports the fleet result.
- watched step failed, was skipped or the
  leg finished without it                  -> failure fallback: an earlier
  step died on the fleet (setup, infra, a real failure), so overflow
  reruns the work. Sequential bash steps mean every earlier failure shows
  up as the watched step being skipped or never running.
- the leg was still unseen, or the API
  unreachable, when `--grace` ran out      -> overflow takes over: nothing
  showed the fleet serving the leg in time.
- a STARTED leg outlived the watcher
  budget (`--watch`), or the run identity
  is missing                              -> overflow takes over.

Every unknown converges on `true`: the probe fails CLOSED by allowing
overflow, never by inventing a fleet success. Only an observed `success`
on the watched step produces `false`. The GitHub-hosted, Cloud Run
(`gcp-x64-run`), and e2-micro (`gcp-x64-vm`) overflow and watch jobs consume
these outputs through `needs.<probe>.outputs.overflow_<KEY>`. The independent
canonical verdict does not consume them; it reads the primary and overflow
job results with `tools/ci_overflow_verdict.py`. A missing, stale or garbage
output can only cost an overflow rerun, never a vacuous green check over work
that did not run. The canonical verdict fails closed when neither the fleet
nor an overflow lane serves the leg.

A takeover is not a cancellation: GitHub offers no per-job cancel here, so
the queued primary still runs when a runner frees and the fleet executes
the leg again. Overflow therefore adds fleet load, and it never hides a
failure — the probe answers only "did the fleet serve the leg in time".

The probe itself always exits 0 and writes one decision per leg to
$GITHUB_OUTPUT as `overflow_<KEY>=true|false`. A probe job must not fail:
overflow decisions must remain visible even during an API outage, and the
independent required check must never be skipped.

The script needs only the standard library, like tools/check_runner_tiers.py.

Usage (from the probe job):

    python3 tools/ci_queue_probe.py \\
      --step "Test" \\
      --leg "311=Test (self-hosted) (3.11)" \\
      --leg "312=Test (self-hosted) (3.12)"
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import NamedTuple

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
# Hosted minutes are scarce, and a loaded fleet routinely takes longer
# than a minute to pick a job up. On 29 Dec 2026 the 60s grace overflowed
# legs that the fleet then served 90–150s after create. 15 minutes lets a
# late primary finish on the fleet before hosted starts. The value is
# configurable with --grace or CI_OVERFLOW_GRACE_SECONDS.
DEFAULT_GRACE_SECONDS = 900
GRACE_ENV = "CI_OVERFLOW_GRACE_SECONDS"
# The primary's own `timeout-minutes` bounds its runtime (30m here), so the
# watcher budget only ever fires on pathological cases; it must cover the
# primary's full lifetime because the probe may start watching mid-run.
DEFAULT_WATCH_SECONDS = 1800
DEFAULT_POLL_SECONDS = 10
PER_PAGE = 100
MAX_PAGES = 5
# One socket read must not be allowed to eat the whole budget: a hung
# connection is an outage, and the poll loop below owns the waiting.
HTTP_TIMEOUT_SECONDS = 15
# How often one poll cycle retries a failed API call, and how long it backs
# off between attempts. Poll cycles repeat until a deadline is hit, so a
# short outage rides out several of them.
RETRIES_PER_POLL = 3
RETRY_BACKOFF_SECONDS = 3.0
MAX_RETRY_AFTER_SECONDS = 30.0
_NON_RETRYABLE_HTTP_STATUSES = frozenset({401, 403, 404})
_STARTED_OR_DONE_STATUSES = frozenset({"in_progress", "completed"})

_LEG_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")

# Internal decision values. _SERVED means the fleet leg PROVED the work
# (the watched step concluded success); everything else converges on
# _TAKEOVER. _write_outputs maps them to the `false` / `true` output
# values the canonical's conditions read.
_SERVED = "served"
_TAKEOVER = "takeover"


class Leg(NamedTuple):
    """One watched primary leg: its output KEY and exact display name."""

    key: str
    name: str


class JobsApiUnreachable(RuntimeError):
    """The jobs API could not be read for a whole poll cycle."""


def default_grace_seconds(env: Mapping[str, str] | None = None) -> int:
    """Return the queue grace, from CI_OVERFLOW_GRACE_SECONDS or the default."""
    mapping = env if env is not None else os.environ
    raw = str(mapping.get(GRACE_ENV, "")).strip()
    if not raw:
        return DEFAULT_GRACE_SECONDS
    try:
        value = int(raw)
    except ValueError as error:
        raise SystemExit(f"{GRACE_ENV} must be an integer number of seconds") from error
    if value < 0:
        raise SystemExit(f"{GRACE_ENV} must be >= 0")
    return value


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Watch the run's self-hosted primary legs and decide per leg "
            "whether the hosted overflow lane runs the work."
        )
    )
    parser.add_argument(
        "--step",
        required=True,
        help=(
            "exact name of the primary's LAST work step, e.g. 'Test' — "
            "earlier failures show up as this step being skipped"
        ),
    )
    parser.add_argument(
        "--leg",
        action="append",
        type=_parse_leg,
        required=True,
        metavar="KEY=DISPLAY NAME",
        help=(
            "a primary leg to watch: the output key and the job's exact "
            "display name, repeatable, e.g. '311=Test (self-hosted) (3.11)'"
        ),
    )
    parser.add_argument(
        "--grace",
        type=int,
        default=None,
        help=(
            "seconds of queue silence before hosted takes over "
            f"(default {DEFAULT_GRACE_SECONDS}, or {GRACE_ENV})"
        ),
    )
    parser.add_argument(
        "--watch",
        type=int,
        default=DEFAULT_WATCH_SECONDS,
        help=(
            "seconds a started leg may be watched before hosted takes over (default %(default)s)"
        ),
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help="seconds between polls (default %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.grace is None:
        args.grace = default_grace_seconds()
    if not math.isfinite(args.poll) or args.poll <= 0:
        parser.error("--poll must be a finite number > 0")
    if args.grace < 0:
        parser.error("--grace must be >= 0")
    if args.watch < 0:
        parser.error("--watch must be >= 0")
    keys = [leg.key for leg in args.leg]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        # Decisions are keyed by KEY, so a repeat would silently fold two
        # legs into one answer.
        parser.error(f"--leg KEY must be unique; repeated: {', '.join(repeated)}")
    return args


def _parse_leg(raw: str) -> Leg:
    key, separator, name = raw.partition("=")
    if not separator or not key.strip() or not name.strip():
        raise argparse.ArgumentTypeError("expected 'KEY=DISPLAY NAME'")
    key = key.strip()
    if not _LEG_KEY_PATTERN.fullmatch(key):
        raise argparse.ArgumentTypeError(
            "KEY must match [A-Za-z0-9_-]+ so it can be written to $GITHUB_OUTPUT"
        )
    return Leg(key=key, name=name.strip())


def _fetch_run_jobs(repo: str, run_id: str, token: str) -> list[dict]:
    """Return every job of the run, paginated.

    Raises the last urllib error to the caller, which owns the retry policy.
    """
    jobs: list[dict] = []
    page = 1
    while True:
        url = (
            f"{API_ROOT}/repos/{repo}/actions/runs/{run_id}/jobs"
            f"?per_page={PER_PAGE}&filter=latest&page={page}"
        )
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": API_VERSION,
            },
        )
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            payload = json.load(response)
        if not isinstance(payload, dict):
            raise ValueError(f"unexpected jobs payload type: {type(payload).__name__}")
        page_jobs = payload.get("jobs")
        if not isinstance(page_jobs, list):
            raise ValueError("jobs payload missing 'jobs' list")
        if not all(isinstance(item, dict) for item in page_jobs):
            raise ValueError("jobs payload contains non-object job entry")
        if not page_jobs:
            return jobs
        jobs.extend(page_jobs)
        raw_total = payload.get("total_count", len(jobs))
        if isinstance(raw_total, bool) or not isinstance(raw_total, int | str):
            raise ValueError(f"unexpected 'total_count' type: {type(raw_total).__name__}")
        total = int(raw_total)
        if len(jobs) >= total or page >= MAX_PAGES:
            return jobs
        page += 1


def _retry_delay(error: urllib.error.HTTPError, *, default: float) -> float:
    if error.code != 429 or error.headers is None:
        return default
    raw = error.headers.get("Retry-After")
    if raw is None:
        return default
    try:
        seconds = float(raw.strip())
    except ValueError:
        return default
    if not math.isfinite(seconds):
        return default
    return max(0.0, min(seconds, MAX_RETRY_AFTER_SECONDS))


def _wait_for_retry(
    attempt: int,
    delay: float,
    *,
    deadline: float | None,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> bool:
    if attempt >= RETRIES_PER_POLL - 1:
        return False
    bounded = min(max(0.0, delay), MAX_RETRY_AFTER_SECONDS)
    if deadline is not None:
        remaining = deadline - clock()
        if remaining <= 0 or bounded >= remaining:
            return False
    sleep(bounded)
    return True


def _fetch_run_jobs_with_retries(
    repo: str,
    run_id: str,
    token: str,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[dict]:
    """Read the run's jobs, riding out a blip; raise JobsApiUnreachable otherwise.

    Permanent auth/not-found errors fail immediately without retrying.
    HTTP 429 honors a capped Retry-After header, and all retry waits stay
    within `deadline` when provided.
    """
    clock_fn = time.monotonic if clock is None else clock
    sleep_fn = time.sleep if sleep is None else sleep
    last_error: BaseException | None = None
    for attempt in range(RETRIES_PER_POLL):
        if deadline is not None and clock_fn() >= deadline:
            break
        try:
            return _fetch_run_jobs(repo, run_id, token)
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code in _NON_RETRYABLE_HTTP_STATUSES:
                print(f"::warning::jobs API returned permanent HTTP {error.code}: {error}")
                raise JobsApiUnreachable(str(error)) from error
            delay = _retry_delay(error, default=RETRY_BACKOFF_SECONDS)
            if not _wait_for_retry(
                attempt, delay, deadline=deadline, clock=clock_fn, sleep=sleep_fn
            ):
                break
        except (urllib.error.URLError, OSError, ValueError) as error:
            last_error = error
            if not _wait_for_retry(
                attempt,
                RETRY_BACKOFF_SECONDS,
                deadline=deadline,
                clock=clock_fn,
                sleep=sleep_fn,
            ):
                break
    print(f"::warning::jobs API unreachable after {RETRIES_PER_POLL} attempts: {last_error}")
    raise JobsApiUnreachable(str(last_error))


def _find_leg(jobs: list[dict], display_name: str) -> dict | None:
    for job in jobs:
        if str(job.get("name")) == display_name:
            return job
    return None


def _watched_step_conclusion(job: dict, step_name: str) -> str | None:
    """Classify the watched work step of one primary leg.

    Returns "success" when the step proved the leg, "failed" when anything
    went wrong (step failure, cancellation, timeout, being skipped, or the
    leg finishing without the step ever running — a failed setup step), or
    None while the answer is not yet known (the leg is still running and
    the step has not concluded).
    """
    leg_completed = str(job.get("status")) == "completed"
    for step in job.get("steps") or []:
        if str(step.get("name")) == step_name:
            if str(step.get("status")) == "completed":
                conclusion = step.get("conclusion")
                return "success" if conclusion == "success" else "failed"
            if leg_completed:
                # The leg finished while the watched step never completed:
                # the step was skipped or cancelled and the work did not run.
                return "failed"
            return None
    if leg_completed:
        # The leg finished without the watched step at all: an earlier step
        # failed on the fleet and the work never started there.
        return "failed"
    return None


def _decide_leg(
    job: dict | None,
    step_name: str,
    takeover_at: float,
    watch_until: float,
    now: float,
) -> str | None:
    """Return _SERVED, _TAKEOVER or None (= keep watching) for one leg.

    `takeover_at` is the grace deadline and applies to every leg the fleet
    has not been seen STARTING: one observed QUEUED, and one the API has
    not shown at all (`job is None`). A leg the fleet started within the
    grace period is watched to completion instead, up to `watch_until`.
    """
    if job is None:
        # Nothing showed this leg: a run the API never listed, or a fetch
        # that stayed silent past the grace. Either way the fleet was not
        # seen serving it in time, so the answer is the same as "queued".
        return _TAKEOVER if now >= takeover_at else None
    if str(job.get("status", "queued")) not in _STARTED_OR_DONE_STATUSES:
        return _TAKEOVER if now >= takeover_at else None
    conclusion = _watched_step_conclusion(job, step_name)
    if conclusion == "success":
        return _SERVED
    if conclusion == "failed":
        return _TAKEOVER
    # The leg started and the watched step has not concluded yet.
    return _TAKEOVER if now >= watch_until else None


def run_probe(
    args: argparse.Namespace,
    legs: list[Leg],
    *,
    fetch=None,
    clock=time.monotonic,
    sleep=time.sleep,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Poll the run until every leg can be decided; never raises, never fails.

    Returns one decision per leg: "false" when the fleet proved the leg,
    "true" when the hosted overflow lane must run the work.
    """
    env = env if env is not None else os.environ
    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    token = env.get("GITHUB_TOKEN", "")
    missing = [
        name
        for name, value in (
            ("GITHUB_RUN_ID", run_id),
            ("GITHUB_REPOSITORY", repo),
            ("GITHUB_TOKEN", token),
        )
        if not value
    ]
    if missing:
        # Without the run identity the question cannot even be asked; a
        # hosted takeover is the fail-closed answer, as for a dead API.
        print(f"::warning::{', '.join(missing)} missing — hosted takes over for every leg")
        return {leg.key: "true" for leg in legs}

    decisions: dict[str, str | None] = {leg.key: None for leg in legs}
    # The last job the API reported for each leg. During an outage a leg the
    # fleet was seen running is judged on that snapshot — still running,
    # still within its watch budget — rather than taken over at the grace
    # deadline as if it had never started.
    last_seen: dict[str, dict] = {}
    start = clock()
    takeover_at = start + args.grace
    watch_until = start + args.grace + args.watch
    while True:
        try:
            jobs: list[dict] | None = (
                fetch(repo, run_id, token)
                if fetch is not None
                else _fetch_run_jobs_with_retries(
                    repo, run_id, token, deadline=watch_until, clock=clock, sleep=sleep
                )
            )
        except Exception as error:  # the probe never fails; treat as outage
            print(f"::warning::jobs fetch raised, treating as an API outage: {error}")
            jobs = None
        # Capture `now` after the fetch completes so an outage straddling the
        # grace deadline triggers takeover immediately instead of sleeping
        # another poll cycle.
        now = clock()
        for leg in legs:
            if decisions[leg.key] is not None:
                continue
            job = _find_leg(jobs, leg.name) if jobs is not None else last_seen.get(leg.key)
            if jobs is not None and job is not None:
                last_seen[leg.key] = job
            decision = _decide_leg(job, args.step, takeover_at, watch_until, now)
            if decision is None:
                continue
            decisions[leg.key] = "false" if decision == _SERVED else "true"
            if decision == _SERVED:
                print(f"leg '{leg.name}': fleet served it (overflow_{leg.key}=false)")
            else:
                print(f"leg '{leg.name}': hosted takes over (overflow_{leg.key}=true)")
        if all(value is not None for value in decisions.values()):
            return {key: str(value) for key, value in decisions.items()}
        remaining = watch_until - clock()
        if remaining <= 0:
            for leg in legs:
                if decisions[leg.key] is None:
                    decisions[leg.key] = "true"
                    print(
                        f"::warning::watcher budget exhausted for '{leg.name}' — hosted takes over"
                    )
            return {key: str(value) for key, value in decisions.items()}
        sleep(min(args.poll, remaining))


def _write_outputs(decisions: dict[str, str]) -> None:
    """Write `overflow_<KEY>=<value>` to $GITHUB_OUTPUT (or stdout locally)."""
    lines = [f"overflow_{key}={value}" for key, value in decisions.items()]
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as stream:
                for line in lines:
                    stream.write(line + "\n")
        except OSError as error:
            print(f"::warning::failed to write GITHUB_OUTPUT ({path}): {error}")
    for line in lines:
        print(line)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    decisions = run_probe(args, args.leg)
    _write_outputs(decisions)
    return 0


if __name__ == "__main__":
    sys.exit(main())
