#!/usr/bin/env python3
"""Flag missing runner tooling and required env-var presence.

The heartbeat already checks git/node/python3. Superman and the x64 image
contract also need pnpm 12.29.0, biome, tsrs, trivy, Deno, `superman`,
`archgate`, and (on Linux x64) the Python `jsonschema` package. `node`
has to report the pinned major 26 (issue #116: a linux-x64 runner passed
this check with Node 22 and failed `superman doctor` — expected major 26 —
right after). `SUPERMAN_DENO_BIN` and `ARCHGATE_BIN` are checked
for presence in the job environment and, when the job does not export
them, in the runner `.env` file. The check reports presence only and never prints
values. Runners and CI jobs must carry no GitHub App private key
(`SUPERMAN_APP_KEY_PATH`); if a legacy runner still defines it prior to the
Superman ticket 185 rollout, a value-free warning is emitted instead of
requiring a secret on runners.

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
from pathlib import Path

PNPM_VERSION = "12.29.0"
NODE_MAJOR = "26"
X64_TOOLS = ("pnpm", "biome", "tsrs", "trivy", "deno", "superman", "archgate")
PRESENCE_ENV_VARS = ("SUPERMAN_DENO_BIN", "ARCHGATE_BIN")
LEGACY_SECRET_ENV_VARS = ("SUPERMAN_APP_KEY_PATH",)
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


def check_node_major(
    *,
    expected: str = NODE_MAJOR,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str | None:
    path = _which("node", which)
    if path is None:
        return "node is not on PATH"
    runner = run if run is not None else subprocess.run
    try:
        completed = runner(
            ["node", "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"node --version failed: {error}"
    version = (completed.stdout or "").strip()
    if completed.returncode != 0:
        return "node --version failed"
    major = version.lstrip("v").split(".", 1)[0]
    if major != expected:
        return f"node major {major} does not match {expected} (node {version!r})"
    return None


def _runner_env_keys(runner_env_path: str | None = None) -> set[str]:
    """Return key names from the runner .env file without recording values."""
    candidates = []
    if runner_env_path:
        candidates.append(runner_env_path)
    else:
        runner_temp = os.environ.get("RUNNER_TEMP")
        if runner_temp:
            # RUNNER_TEMP is <runner-home>/_work/_temp.
            candidates.append(str(Path(runner_temp).resolve().parent.parent / ".env"))
        workspace = os.environ.get("GITHUB_WORKSPACE")
        if workspace:
            here = Path(workspace).resolve()
            for parent in (here, *here.parents):
                if (parent / ".runner").is_file() or (parent / ".env").is_file():
                    candidates.append(str(parent / ".env"))
                    break
        candidates.append(str(Path.cwd() / ".env"))
    keys: set[str] = set()
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            raw_lhs = stripped.split("=", 1)[0].strip()
            if raw_lhs.startswith("export") and len(raw_lhs) > 6 and raw_lhs[6].isspace():
                raw_lhs = raw_lhs[6:].strip()
            key = raw_lhs
            if key:
                keys.add(key)
    return keys


def check_env_present(
    name: str,
    env: Mapping[str, str] | None = None,
    runner_keys: set[str] | None = None,
) -> str | None:
    """Require the key to exist in the job env or runner .env; never print the value."""
    mapping = env if env is not None else os.environ
    if name in mapping and mapping[name] != "":
        return None
    keys = runner_keys if runner_keys is not None else _runner_env_keys()
    if name in keys:
        return None
    return f"{name} is absent from the job environment and the runner .env"


def evaluate_tier(
    tier: str,
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    runner_keys: set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if tier != LINUX_X64_TIER:
        return errors
    pnpm_error = check_pnpm_version(which=which, run=run)
    if pnpm_error:
        errors.append(pnpm_error)
    node_error = check_node_major(which=which, run=run)
    if node_error:
        errors.append(node_error)
    for tool in X64_TOOLS:
        if tool == "pnpm":
            continue
        tool_error = check_command_present(tool, which=which)
        if tool_error:
            errors.append(tool_error)
    jsonschema_error = check_jsonschema_import(run=run)
    if jsonschema_error:
        errors.append(jsonschema_error)
    if runner_keys is None:
        runner_keys = _runner_env_keys() if env is None else set()
    mapping = env if env is not None else os.environ
    for name in PRESENCE_ENV_VARS:
        env_error = check_env_present(name, env, runner_keys)
        if env_error:
            errors.append(env_error)
        elif (name in mapping and mapping[name] != "") or name in runner_keys:
            print(f"{name}: present")
    for secret_name in LEGACY_SECRET_ENV_VARS:
        if (secret_name in mapping and mapping[secret_name] != "") or secret_name in runner_keys:
            print(
                f"::warning::{secret_name} is present on this runner; "
                "remove GitHub App private key paths once Superman ticket 185 is deployed "
                "(CI jobs must carry no secrets)"
            )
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
            f"(pnpm {PNPM_VERSION}, node major {NODE_MAJOR}, biome, tsrs, trivy, deno, "
            "superman, archgate, jsonschema, SUPERMAN_DENO_BIN, ARCHGATE_BIN present)"
        )
        return 0
    for error in errors:
        print(f"::error::{error}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
