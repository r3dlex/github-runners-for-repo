#!/usr/bin/env python3
"""Aggregate overflow-lane results for a required check.

The required job is skipped when the fleet served the leg (overflow=false).
When overflow ran, this verdict succeeds only if GitHub-hosted work
succeeded, or Cloud Run succeeded after hosted could not execute, or the
e2-micro VM succeeded after Cloud Run could not execute.

A real hosted test failure (hosted_executed=true) is never overwritten by
a later GCP rerun.

Usage:
    python3 tools/ci_overflow_verdict.py \\
      --hosted-result success --hosted-executed true \\
      --gcp-result skipped --vm-result skipped
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence


def verdict(
    *,
    hosted_result: str,
    hosted_executed: str,
    gcp_result: str,
    gcp_executed: str,
    vm_result: str,
) -> tuple[int, str]:
    hosted_result = (hosted_result or "").strip().lower()
    hosted_executed = (hosted_executed or "").strip().lower()
    gcp_result = (gcp_result or "").strip().lower()
    gcp_executed = (gcp_executed or "").strip().lower()
    vm_result = (vm_result or "").strip().lower()

    if hosted_result == "success":
        return 0, "hosted overflow served the leg"
    if hosted_executed == "true":
        return 1, "hosted overflow executed and failed"
    if gcp_result == "success":
        return 0, "Cloud Run overflow served the leg"
    if gcp_executed == "true":
        return 1, "Cloud Run overflow executed and failed"
    if vm_result == "success":
        return 0, "e2-micro overflow served the leg"
    return 1, "no overflow lane served the leg"


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Aggregate overflow-lane results.")
    parser.add_argument("--hosted-result", default="")
    parser.add_argument("--hosted-executed", default="")
    parser.add_argument("--gcp-result", default="")
    parser.add_argument("--gcp-executed", default="")
    parser.add_argument("--vm-result", default="")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    code, message = verdict(
        hosted_result=args.hosted_result,
        hosted_executed=args.hosted_executed,
        gcp_result=args.gcp_result,
        gcp_executed=args.gcp_executed,
        vm_result=args.vm_result,
    )
    stream = sys.stdout if code == 0 else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
