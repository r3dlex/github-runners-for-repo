#!/usr/bin/env python3
"""Decide a required check from the fleet probe and overflow lanes.

The required check always runs. It passes when the fleet probe literally
said the fleet served the leg (`overflow=false`). Otherwise it passes only
when an overflow lane served the work: GitHub-hosted first, then Cloud Run,
then the e2-micro. A real hosted failure is never overwritten by a later
GCP rerun. A missing probe answer fails closed.

Usage:
    python3 tools/ci_overflow_verdict.py --overflow false
    python3 tools/ci_overflow_verdict.py --overflow true \\
      --hosted-result success --hosted-executed true
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence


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
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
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
