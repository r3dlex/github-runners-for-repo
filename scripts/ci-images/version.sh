#!/usr/bin/env bash
# Print or advance the semantic version of one CI image profile.
# Usage: version.sh <profile> [major|minor|patch] [--write]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILE="${1:-}"
BUMP="${2:-}"
WRITE="${3:-}"
BASE_PROFILE="base"
JOB_BASE_PROFILE="base-job"

usage() {
  echo "usage: version.sh <profile> [major|minor|patch] [--write]" >&2
  echo "  profile: ${BASE_PROFILE} | node-deno | python | rust-go | ${JOB_BASE_PROFILE}" >&2
}

case "${PROFILE}" in
  "${BASE_PROFILE}" | node-deno | python | rust-go)
    VERSION_FILE="${ROOT}/profiles/${PROFILE}/VERSION" ;;
  "${JOB_BASE_PROFILE}")
    VERSION_FILE="${ROOT}/job-profiles/base/VERSION" ;;
  *) usage; exit 2 ;;
esac

case "${BUMP}" in
  "" | major | minor | patch) ;;
  *) usage; exit 2 ;;
esac
if [[ -n "${WRITE}" && "${WRITE}" != "--write" ]]; then
  usage
  exit 2
fi
if [[ -z "${BUMP}" && -n "${WRITE}" ]]; then
  echo "error: --write requires a bump type" >&2
  exit 2
fi

if [[ ! -f "${VERSION_FILE}" ]]; then
  echo "error: missing version file: ${VERSION_FILE}" >&2
  exit 1
fi
# Read the file verbatim except for its terminating newlines (command
# substitution strips exactly those). Any other whitespace — leading or
# trailing spaces, tabs, internal blanks, a second version line — stays in
# CURRENT and fails the semantic-version check below instead of being
# silently stripped away.
CURRENT="$(cat "${VERSION_FILE}")"
if [[ ! "${CURRENT}" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
  echo "error: invalid semantic version in ${VERSION_FILE}: ${CURRENT}" >&2
  exit 1
fi

if [[ -z "${BUMP}" ]]; then
  printf 'v%s\n' "${CURRENT}"
  exit 0
fi

MAJOR="${BASH_REMATCH[1]}"
MINOR="${BASH_REMATCH[2]}"
PATCH="${BASH_REMATCH[3]}"
case "${BUMP}" in
  major) NEXT="$((MAJOR + 1)).0.0" ;;
  minor) NEXT="${MAJOR}.$((MINOR + 1)).0" ;;
  patch) NEXT="${MAJOR}.${MINOR}.$((PATCH + 1))" ;;
esac

if [[ "${WRITE}" == "--write" ]]; then
  tmp="$(mktemp "${VERSION_FILE}.XXXXXX")"
  printf '%s\n' "${NEXT}" > "${tmp}"
  mv -f "${tmp}" "${VERSION_FILE}"
fi
printf 'v%s\n' "${NEXT}"
