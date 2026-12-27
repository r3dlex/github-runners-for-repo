#!/usr/bin/env bash
# version.sh — Semantic versioning for CI image profiles
# Usage: ./version.sh <profile> [major|minor|patch]
# Prints the next version tag for the given profile.

set -euo pipefail

PROFILE="${1:-}"
BUMP="${2:-patch}"
REGISTRY="ghcr.io/r3dlex"

if [[ -z "$PROFILE" ]]; then
  echo "usage: version.sh <profile> [major|minor|patch]" >&2
  echo "  profile: base | node-deno | python | rust-go" >&2
  exit 1
fi

if [[ ! "$BUMP" =~ ^(major|minor|patch)$ ]]; then
  echo "error: bump must be major, minor, or patch" >&2
  exit 1
fi

IMAGE="${REGISTRY}/ci-${PROFILE}"

# Fetch latest version tag from ghcr.io (or use 0.0.0 if none exists)
LATEST=$(git ls-remote --tags https://github.com/r3dlex/github-runners-for-repo.git \
  | grep -oP "refs/tags/ci-${PROFILE}-v\K[0-9]+\.[0-9]+\.[0-9]+" \
  | sort -V | tail -1 || echo "0.0.0")

if [[ "$LATEST" == "0.0.0" ]]; then
  case "$BUMP" in
    major) NEXT="1.0.0" ;;
    minor) NEXT="0.1.0" ;;
    patch) NEXT="0.1.0" ;;
  esac
else
  IFS='.' read -r MAJOR MINOR PATCH <<< "$LATEST"
  case "$BUMP" in
    major) NEXT="$((MAJOR + 1)).0.0" ;;
    minor) NEXT="${MAJOR}.$((MINOR + 1)).0" ;;
    patch) NEXT="${MAJOR}.${MINOR}.$((PATCH + 1))" ;;
  esac
fi

echo "ci-${PROFILE}-v${NEXT}"
