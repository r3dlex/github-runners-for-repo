#!/usr/bin/env python3
"""Flag missing runner tooling and required env-var presence.

The heartbeat already checks git/node/python3. Superman and the x64 image
contract also need pnpm 12.29.0, biome, tsrs, trivy, Deno, and (on Linux
x64) the Python `jsonschema` package. Two Superman path variables must be
present in the job environment; this check reports presence only and never
prints their values.

The extra tools are required on the linux-x64 heartbeat tier. The
arm64-mini containers ship almost no host toolchain, so applying the x64
contract there would keep the heartbeat red on a pool that is not supposed
to carry it.

Usage:
    python3 tools/check_runner_tooling.py --tier linux-x64

Exit codes:
    0  every required tool and env var is present
    1  at least one requirement is missing
    2  the check could not run
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

PNPM_VERSION = "12.29.0"
X64_TOOLS = ("pnpm", "biome", "tsrs", "trivy", "deno")
PRESENCE_ENV_VARS = ("SUPERMAN_DENO_BIN", "SUPERMAN_APP_KEY_PATH")
LINUX_X64_TIER = "linux-x64"


def _which(name: str, which: Callable[[str], str | None] | None = None) -> str | None:
    finder = which if which is not None else shutil.which
    return finder(name)


def check_pnpm_version(
    *,
    expected: str = PNPM_VERSION,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str | None:
    path = _which("pnpm", which)
    if path is None:
        return "pnpm is not on PATH"
    runner = run if run is not None else subprocess.run
    try:
        completed = runner(
            ["pnpm", "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"pnpm --version failed: {error}"
    version = (completed.stdout or "").strip()
    if completed.returncode != 0:
        return "pnpm --version failed"
    if version != expected:
        return f"pnpm version {version!r} does not match {expected}"
    return None


def check_command_present(
    name: str, *, which: Callable[[str], str | None] | None = None
) -> str | None:
    if _which(name, which) is None:
        return f"{name} is not on PATH"
    return None


def check_jsonschema_import(
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    runner = run if run is not None else subprocess.run
    try:
        completed = runner(
            [sys.executable, "-c", "import jsonschema"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"python jsonschema import failed: {error}"
    if completed.returncode != 0:
        return "python jsonschema is not importable"
    return None


def check_env_present(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """Require a non-empty env var without reading or reporting its value."""
    mapping = env if env is not None else os.environ
    if name not in mapping:
        return f"{name} is unset"
    if mapping[name] == "":
        return f"{name} is empty"
    return None


def evaluate_tier(
    tier: str,
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[str]:
    errors: list[str] = []
    if tier != LINUX_X64_TIER:
        return errors
    pnpm_error = check_pnpm_version(which=which, run=run)
    if pnpm_error:
        errors.append(pnpm_error)
    for tool in X64_TOOLS:
        if tool == "pnpm":
            continue
        tool_error = check_command_present(tool, which=which)
        if tool_error:
            errors.append(tool_error)
    jsonschema_error = check_jsonschema_import(run=run)
    if jsonschema_error:
        errors.append(jsonschema_error)
    for name in PRESENCE_ENV_VARS:
        env_error = check_env_present(name, env)
        if env_error:
            errors.append(env_error)
    return errors


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Flag missing runner tooling and required env-var presence."
    )
    parser.add_argument(
        "--tier",
        required=True,
        help="heartbeat tier name, e.g. linux-x64",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    errors = evaluate_tier(args.tier)
    if args.tier != LINUX_X64_TIER:
        print(f"tier {args.tier}: extra x64 tooling contract not required")
        return 0
    if not errors:
        print(
            "linux-x64 tooling OK "
            f"(pnpm {PNPM_VERSION}, biome, tsrs, trivy, deno, jsonschema, "
            "SUPERMAN_DENO_BIN present, SUPERMAN_APP_KEY_PATH present)"
        )
        return 0
    for error in errors:
        print(f"::error::{error}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
