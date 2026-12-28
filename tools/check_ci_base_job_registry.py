"""Fail-closed registry preflight for the ARCH-008 ci-base-job pilot.

The workflow supplies GH_TOKEN through gh's environment and names the immutable
image to inspect. Package metadata and manifest JSON must prove every required
property; malformed responses and command failures never pass.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from typing import Any, Sequence

REQUIRED_PLATFORMS = {("linux", "amd64"), ("linux", "arm64")}


class RegistryError(RuntimeError):
    """A registry command failed or returned malformed JSON."""


def _run_json(command: Sequence[str]) -> Any:
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
        raise RegistryError(f"{command[0]} exited {result.returncode}: {detail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RegistryError(f"{command[0]} returned malformed JSON: {exc}") from exc


def package_errors(package: Any, owner: str, repository: str) -> list[str]:
    """Return every way package metadata violates the private-link contract."""
    if not isinstance(package, dict):
        return ["package response is not a JSON object"]

    errors = []
    visibility = package.get("visibility")
    if visibility != "private":
        errors.append(f"package visibility is {visibility!r}, expected 'private'")

    package_type = package.get("package_type")
    if package_type != "container":
        errors.append(f"package type is {package_type!r}, expected 'container'")

    package_owner = package.get("owner")
    actual_owner = package_owner.get("login") if isinstance(package_owner, dict) else None
    if not isinstance(actual_owner, str) or actual_owner.lower() != owner.lower():
        errors.append(f"package owner is {actual_owner!r}, expected {owner!r}")

    linked = package.get("repository")
    linked_name = linked.get("full_name") if isinstance(linked, dict) else None
    if not isinstance(linked_name, str) or linked_name.lower() != repository.lower():
        errors.append(f"package repository link is {linked_name!r}, expected {repository!r}")

    return errors


def manifest_errors(document: Any) -> list[str]:
    """Return malformed entries and any missing required Linux platform."""
    if not isinstance(document, dict) or not isinstance(document.get("manifests"), list):
        return ["manifest response has no manifests array"]

    errors = []
    platforms: set[tuple[str, str]] = set()
    for index, entry in enumerate(document["manifests"]):
        if not isinstance(entry, dict):
            errors.append(f"manifest entry {index} is not an object")
            continue
        platform = entry.get("platform")
        if not isinstance(platform, dict):
            errors.append(f"manifest entry {index} has no platform object")
            continue
        os_name = platform.get("os")
        architecture = platform.get("architecture")
        if not isinstance(os_name, str) or not isinstance(architecture, str):
            errors.append(f"manifest entry {index} has an incomplete platform")
            continue
        platforms.add((os_name, architecture))

    missing = REQUIRED_PLATFORMS - platforms
    if missing:
        names = ", ".join(f"{os_name}/{arch}" for os_name, arch in sorted(missing))
        errors.append(f"missing required platforms: {names}")
    return errors


def _owner_collection(repository: str) -> str:
    document = _run_json(["gh", "api", f"repos/{repository}"])
    owner = document.get("owner") if isinstance(document, dict) else None
    owner_type = owner.get("type") if isinstance(owner, dict) else None
    if owner_type == "Organization":
        return "orgs"
    if owner_type == "User":
        return "users"
    raise RegistryError(f"unsupported repository owner type {owner_type!r}")


def run_preflight(image: str, owner: str, repository: str) -> list[str]:
    """Validate package metadata before spending a manifest registry read."""
    collection = _owner_collection(repository)
    package = _run_json(["gh", "api", f"{collection}/{owner}/packages/container/ci-base-job"])
    errors = package_errors(package, owner, repository)
    if errors:
        return errors

    document = _run_json(["docker", "buildx", "imagetools", "inspect", "--raw", image])
    return manifest_errors(document)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify the private ci-base-job package link and multi-arch manifest."
    )
    parser.add_argument("--image", required=True, help="Immutable ci-base-job image reference")
    parser.add_argument("--owner", default=os.environ.get("GITHUB_REPOSITORY_OWNER"))
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.owner or not args.repository:
        print("::error::GITHUB_REPOSITORY_OWNER and GITHUB_REPOSITORY are required")
        return 2

    try:
        errors = run_preflight(args.image, args.owner, args.repository)
    except RegistryError as exc:
        print(f"::error::{exc}")
        return 1

    if errors:
        for error in errors:
            print(f"::error::{error}")
        return 1

    print(
        "verified private package, repository association, and linux/amd64 + linux/arm64 manifests"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
