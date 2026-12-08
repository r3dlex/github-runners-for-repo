"""Pick where a job runs: the self-hosted fleet while it has room, GitHub-hosted on a surge.

GitHub Actions has no native fallback for `runs-on`. A job that asks for
self-hosted labels waits in the queue - for up to 24 hours - while every
matching runner is busy, and a job-level `timeout-minutes` does not help:
its clock starts when the job starts RUNNING, not when it is queued. The
org pays for GitHub-hosted minutes (Team plan: 3000 included minutes a
month for private repositories, unlimited for public ones) that sit
unused while the queue grows.

This selector runs in a tiny job on a GitHub-hosted runner BEFORE the
real work, reads the org's runner inventory and answers one question:
does the self-hosted pool for these labels have an idle runner right
now? If it does, the job goes to the fleet. If every matching runner is
busy (a surge) or none is online (an outage), the job goes to the
GitHub-hosted fallback instead of waiting.

Usage (environment, as the composite action passes it):

    SELECTOR_TOKEN=...            org token that can read self-hosted runners
    SELECTOR_ORG=r3dlex           defaults to the owner of GITHUB_REPOSITORY
    SELECTOR_LABELS=self-hosted,ubuntu-latest
    SELECTOR_FALLBACK=ubuntu-latest
    SELECTOR_MIN_IDLE=1           idle runners required to choose the fleet
    SELECTOR_MODE=auto            auto | self-hosted | hosted
    SELECTOR_ON_ERROR=self-hosted pool to use when the fleet cannot be read
    python3 tools/select_runner.py

Every input can also be given as a flag (`--labels`, `--fallback`, ...).

Outputs (written to $GITHUB_OUTPUT when it is set, printed otherwise):

    runs-on   JSON for `runs-on: ${{ fromJSON(...) }}`
    pool      self-hosted | hosted
    reason    one line explaining the choice
    idle      idle matching runners (-1 when unknown)
    online    online matching runners (-1 when unknown)

The token needs read access to the org's self-hosted runners: a
fine-grained PAT with the organisation permission "Self-hosted runners:
Read-only", or a classic PAT with `admin:org`. The workflow's own
GITHUB_TOKEN cannot list org runners (HTTP 403). Without a token the
selector cannot see the fleet and uses the `on-error` pool - by default
the fleet, which is exactly what the workflows did before the selector.

The selector needs Python 3.9 or newer and the standard library only.

Trade-off: the inventory is a snapshot. Two workflows that select at the
same instant can both see the same idle runner, and one of them then
waits for it. `min-idle` lets a workflow that fans out into N parallel
jobs ask for N idle runners at once.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Sequence

API_ROOT = "https://api.github.com"

MODES = ("auto", "self-hosted", "hosted")
POOLS = ("self-hosted", "hosted")

DEFAULT_LABELS = "self-hosted,ubuntu-latest"
DEFAULT_FALLBACK = "ubuntu-latest"


@dataclass(frozen=True)
class Runner:
    """One self-hosted runner of the org, as the inventory reports it."""

    name: str
    online: bool
    busy: bool
    labels: frozenset[str]

    @classmethod
    def from_api(cls, payload: dict) -> Runner:
        return cls(
            name=str(payload.get("name", "")),
            online=payload.get("status") == "online",
            busy=bool(payload.get("busy")),
            labels=frozenset(
                str(label.get("name", "")).lower() for label in payload.get("labels") or []
            ),
        )

    def carries(self, labels: Sequence[str]) -> bool:
        """Whether this runner can take a job asking for `labels`.

        A `runs-on` label list is AND-ed, and GitHub compares labels
        case-insensitively.
        """
        return all(label.lower() in self.labels for label in labels)


@dataclass(frozen=True)
class Decision:
    """Where the job goes and why."""

    pool: str
    runs_on: list[str] | str
    reason: str
    idle: int = -1
    online: int = -1

    def outputs(self) -> dict[str, str]:
        return {
            "runs-on": json.dumps(self.runs_on),
            "pool": self.pool,
            "reason": self.reason,
            "idle": str(self.idle),
            "online": str(self.online),
        }


def split_labels(value: str | None) -> list[str]:
    """Parse a label list given as `a,b,c` or as a JSON array or string."""
    text = (value or "").strip()
    if not text:
        return []
    if text.startswith("[") or text.startswith('"'):
        parsed = json.loads(text)
        items = [parsed] if isinstance(parsed, str) else list(parsed)
        return [str(item).strip() for item in items if str(item).strip()]
    return [item.strip() for item in text.split(",") if item.strip()]


def runs_on_value(labels: list[str]) -> list[str] | str:
    """A single label is a plain string, as a hand-written `runs-on` would be."""
    return labels[0] if len(labels) == 1 else labels


def decide(
    *,
    labels: list[str],
    fallback: list[str],
    min_idle: int,
    mode: str,
    on_error: str,
    runners: list[Runner] | None,
    error: str | None = None,
) -> Decision:
    """Choose the pool. `runners` is None when the inventory could not be read."""
    self_hosted = runs_on_value(labels)
    hosted = runs_on_value(fallback)

    def pick(pool: str, reason: str, idle: int = -1, online: int = -1) -> Decision:
        runs_on = self_hosted if pool == "self-hosted" else hosted
        return Decision(pool=pool, runs_on=runs_on, reason=reason, idle=idle, online=online)

    if mode == "self-hosted":
        return pick("self-hosted", "mode forces the self-hosted fleet")
    if mode == "hosted":
        return pick("hosted", "mode forces GitHub-hosted runners")

    if runners is None:
        return pick(on_error, f"runner inventory unavailable ({error}); using on-error pool")

    matching = [runner for runner in runners if runner.carries(labels)]
    online = [runner for runner in matching if runner.online]
    idle = [runner for runner in online if not runner.busy]

    if not online:
        return pick(
            "hosted",
            f"no online self-hosted runner carries {labels} "
            f"({len(matching)} registered); overflowing to GitHub-hosted",
            idle=0,
            online=0,
        )
    if len(idle) >= min_idle:
        return pick(
            "self-hosted",
            f"{len(idle)} of {len(online)} matching runners idle (need {min_idle})",
            idle=len(idle),
            online=len(online),
        )
    return pick(
        "hosted",
        f"surge: {len(idle)} of {len(online)} matching runners idle (need {min_idle}); "
        "overflowing to GitHub-hosted",
        idle=len(idle),
        online=len(online),
    )


def _api_get(url: str, token: str, timeout: float = 15.0) -> tuple[dict, str | None]:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "r3dlex-select-runner",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
        return payload, _next_link(response.headers.get("Link"))


def _next_link(header: str | None) -> str | None:
    for part in (header or "").split(","):
        section = part.split(";")
        if len(section) >= 2 and section[1].strip() == 'rel="next"':
            return section[0].strip().lstrip("<").rstrip(">")
    return None


Fetcher = Callable[[str, str], "tuple[dict, str | None]"]


def fetch_runners(org: str, token: str, get: Fetcher = _api_get) -> list[Runner]:
    """Read every self-hosted runner registered to the org."""
    url: str | None = f"{API_ROOT}/orgs/{org}/actions/runners?per_page=100"
    runners: list[Runner] = []
    while url:
        payload, url = get(url, token)
        runners.extend(Runner.from_api(item) for item in payload.get("runners") or [])
    return runners


def write_outputs(decision: Decision, output_path: str | None, summary_path: str | None) -> None:
    outputs = decision.outputs()
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            for key, value in outputs.items():
                handle.write(f"{key}={value}\n")
    else:
        for key, value in outputs.items():
            print(f"{key}={value}")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(
                f"### Runner selection: `{decision.pool}`\n\n"
                f"- runs-on: `{outputs['runs-on']}`\n"
                f"- reason: {decision.reason}\n"
            )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    env = os.environ
    repo_owner = env.get("GITHUB_REPOSITORY", "").partition("/")[0]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--labels", default=env.get("SELECTOR_LABELS") or DEFAULT_LABELS)
    parser.add_argument("--fallback", default=env.get("SELECTOR_FALLBACK") or DEFAULT_FALLBACK)
    parser.add_argument("--min-idle", type=int, default=int(env.get("SELECTOR_MIN_IDLE") or 1))
    parser.add_argument("--mode", default=(env.get("SELECTOR_MODE") or "auto").lower())
    parser.add_argument(
        "--on-error", default=(env.get("SELECTOR_ON_ERROR") or "self-hosted").lower()
    )
    parser.add_argument("--org", default=env.get("SELECTOR_ORG") or repo_owner)
    args = parser.parse_args(argv)
    if args.mode not in MODES:
        parser.error(f"--mode must be one of {MODES}, got {args.mode!r}")
    if args.on_error not in POOLS:
        parser.error(f"--on-error must be one of {POOLS}, got {args.on_error!r}")
    if args.min_idle < 1:
        parser.error("--min-idle must be at least 1")
    return args


def main(argv: Sequence[str] | None = None, get: Fetcher = _api_get) -> int:
    args = _parse_args(argv)
    labels = split_labels(args.labels)
    fallback = split_labels(args.fallback)
    if not labels or not fallback:
        print("select_runner: --labels and --fallback must not be empty", file=sys.stderr)
        return 2

    token = os.environ.get("SELECTOR_TOKEN", "")
    runners: list[Runner] | None = None
    error: str | None = None
    if args.mode == "auto":
        if not token:
            error = "no SELECTOR_TOKEN"
        elif not args.org:
            error = "no org"
        else:
            try:
                runners = fetch_runners(args.org, token, get)
            except urllib.error.HTTPError as exc:
                error = f"HTTP {exc.code}"
            except (urllib.error.URLError, OSError, ValueError) as exc:
                error = type(exc).__name__

    decision = decide(
        labels=labels,
        fallback=fallback,
        min_idle=args.min_idle,
        mode=args.mode,
        on_error=args.on_error,
        runners=runners,
        error=error,
    )
    print(f"select_runner: {decision.pool} -> {json.dumps(decision.runs_on)} ({decision.reason})")
    if error and args.mode == "auto":
        print(f"::warning title=Runner selector::{decision.reason}")
    write_outputs(decision, os.environ.get("GITHUB_OUTPUT"), os.environ.get("GITHUB_STEP_SUMMARY"))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
