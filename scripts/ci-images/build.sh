#!/usr/bin/env bash
# Build CI image profiles, then publish latest only after every selected build
# has succeeded. PUSH=1 publishes to the registry; the default is a local build.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REGISTRY="${REGISTRY:-ghcr.io}"
NAMESPACE="${NAMESPACE:-r3dlex}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
PUSH="${PUSH:-0}"
PLATFORMS="${PLATFORMS:-}"
PROFILE="${1-all}"
BASE_PROFILE="base"
JOB_BASE_PROFILE="base-job"
PROFILES=("${BASE_PROFILE}" node-deno python rust-go)
JOB_PROFILES=("${JOB_BASE_PROFILE}")
SOURCE_URL="${SOURCE_URL:-}"
if [[ -z "${SOURCE_URL}" && -n "${GITHUB_REPOSITORY:-}" ]]; then
  SOURCE_URL="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY}"
fi

die() { echo "error: $*" >&2; exit 1; }

[[ $# -le 1 ]] || die "usage: build.sh [profile]"
[[ -n "${PROFILE}" ]] || die "profile selector must not be empty; refusing to fall back to 'all'"

case "${PUSH}" in
  1 | true | TRUE) PUSH=1 ;;
  0 | false | FALSE) PUSH=0 ;;
  *) die "PUSH must be 0/1 or false/true (got '${PUSH}')" ;;
esac

case "${PROFILE}" in
  all) SELECTED=("${PROFILES[@]}") ;;
  job-all) SELECTED=("${JOB_PROFILES[@]}") ;;
  combined-all) SELECTED=("${PROFILES[@]}" "${JOB_PROFILES[@]}") ;;
  "${BASE_PROFILE}" | node-deno | python | rust-go | "${JOB_BASE_PROFILE}") SELECTED=("${PROFILE}") ;;
  *) die "unknown profile '${PROFILE}' (expected all, job-all, combined-all, ${BASE_PROFILE}, node-deno, python, rust-go, or ${JOB_BASE_PROFILE})" ;;
esac

if [[ "${PUSH}" -eq 1 ]]; then
  for selected_profile in "${SELECTED[@]}"; do
    if [[ "${selected_profile}" == "${JOB_BASE_PROFILE}" && -z "${SOURCE_URL}" ]]; then
      die "publishing ${JOB_BASE_PROFILE} requires SOURCE_URL or GITHUB_REPOSITORY so the package links to its workflow repository"
    fi
  done
fi

if [[ -z "${PLATFORMS}" ]]; then
  if [[ "${PUSH}" -eq 1 ]]; then
    PLATFORMS="linux/amd64,linux/arm64"
  else
    daemon_arch="$("${DOCKER_BIN}" info --format '{{.Architecture}}')"
    case "${daemon_arch}" in
      x86_64 | amd64) PLATFORMS="linux/amd64" ;;
      aarch64 | arm64) PLATFORMS="linux/arm64" ;;
      *) die "unsupported Docker daemon architecture '${daemon_arch}'" ;;
    esac
  fi
fi
if [[ "${PUSH}" -eq 0 && "${PLATFORMS}" == *,* ]]; then
  die "local --load builds accept exactly one platform; use PUSH=1 for multi-arch publishing"
fi

SHA="${GITHUB_SHA:-$(git -C "${ROOT}" rev-parse HEAD)}"
SHORT_SHA="${SHA:0:7}"
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

version_for() { bash "${ROOT}/version.sh" "${1}"; }

# A digest is exactly sha256: followed by 64 lowercase hex characters.
is_sha256_digest() {
  local digest="${1:-}"
  [[ "${digest}" == sha256:* ]] || return 1
  local hex="${digest#sha256:}"
  [[ "${#hex}" -eq 64 && "${hex}" =~ ^[0-9a-f]+$ ]]
}

# An immutable image reference names the image AND a complete digest:
# <name>[:<tag>]@sha256:<64 hex>. A bare version tag or :latest is mutable
# and never acceptable for a pushed derived build.
is_digest_pinned() {
  local ref="${1:-}"
  [[ "${ref}" == ?*@sha256:* ]] || return 1
  is_sha256_digest "${ref#*@}"
}

# Return success only for an explicit registry/Buildx absent-tag response.
# Buildx v0.39.1 uses containerd's resolver, which formats a registry 404 as
# "<reference>: not found". Distribution also defines MANIFEST_UNKNOWN with
# the message "manifest unknown". Do not broaden this to arbitrary failures:
# an inspect error is not evidence that a tag is absent.
is_absent_inspect_error() {
  local output="${1:-}"
  local ref="${2:-}"
  local normalized normalized_ref
  normalized="$(printf '%s' "${output}" | tr '[:upper:]' '[:lower:]')"
  normalized_ref="$(printf '%s' "${ref}" | tr '[:upper:]' '[:lower:]')"
  [[ -n "${normalized//[[:space:]]/}" ]] || return 1

  # Authentication, authorization, transport, and parsing failures can wrap
  # or mention not-found text. They must never authorize a push.
  if [[ "${normalized}" =~ (unauthorized|authentication|authorization|permission|denied|forbidden|too[[:space:]_-]*many[[:space:]_-]*requests|rate[[:space:]_-]*limit|401|403|429|500|502|503|504|dial[[:space:]]|no[[:space:]]such[[:space:]]host|network|timeout|timed[[:space:]]out|deadline[[:space:]]exceeded|tls|certificate|connection[[:space:]]reset|connection[[:space:]]refused|temporary[[:space:]]failure|malformed|invalid[[:space:]]json|unexpected[[:space:]]eof) ]]; then
    return 1
  fi

  # Explicit distribution/registry manifest-absence forms.
  if [[ "${normalized}" =~ manifest[[:space:]]unknown ||
        "${normalized}" =~ manifest_unknown ||
        "${normalized}" =~ no[[:space:]]such[[:space:]]manifest ||
        "${normalized}" =~ manifest[[:space:]]not[[:space:]]found ]]; then
    return 0
  fi

  # containerd's "<ref>: not found" form. Requiring the reference keeps a
  # bare "not found" (which can come from a local tool) ambiguous and fatal.
  if [[ -n "${normalized_ref}" && "${normalized}" == *"${normalized_ref}: not found"* ]]; then
    return 0
  fi
  return 1
}

image_for() { printf '%s/%s/ci-%s' "${REGISTRY}" "${NAMESPACE}" "${1}"; }

is_root_profile() {
  case "${1}" in
    "${BASE_PROFILE}" | "${JOB_BASE_PROFILE}") return 0 ;;
    *) return 1 ;;
  esac
}

is_derived_runner_profile() {
  case "${1}" in
    node-deno | python | rust-go) return 0 ;;
    *) return 1 ;;
  esac
}

dockerfile_for() {
  case "${1}" in
    "${JOB_BASE_PROFILE}") printf '%s/job-profiles/base/Dockerfile' "${ROOT}" ;;
    *) printf '%s/profiles/%s/Dockerfile' "${ROOT}" "${1}" ;;
  esac
}

build_one() {
  local profile="${1}"
  local base_ref="${2:-}"
  local version image metadata
  version="$(version_for "${profile}")"
  image="$(image_for "${profile}")"
  metadata="${TMP}/${profile}.json"
  local args=(
    buildx build
    --platform "${PLATFORMS}"
    --file "$(dockerfile_for "${profile}")"
    --metadata-file "${metadata}"
    --label "org.opencontainers.image.version=${version}"
    --label "org.opencontainers.image.revision=${SHA}"
    -t "${image}:${version}"
  )
  if [[ "${profile}" == "${JOB_BASE_PROFILE}" ]]; then
    if [[ -n "${SOURCE_URL}" ]]; then
      args+=(--label "org.opencontainers.image.source=${SOURCE_URL}")
    fi
  else
    args+=(-t "${image}:sha-${SHORT_SHA}")
  fi
  if [[ "${PUSH}" -eq 1 ]]; then
    args+=(--push)
  else
    args+=(--load)
  fi
  if ! is_root_profile "${profile}"; then
    [[ -n "${base_ref}" ]] || die "no base image reference for ${profile}"
    if [[ "${PUSH}" -eq 1 ]] && ! is_digest_pinned "${base_ref}"; then
      die "refusing to push ${profile} from the mutable base reference '${base_ref}'; expected an immutable <image>@sha256:<64 hex> reference"
    fi
    args+=(--build-arg "BASE_IMAGE=${base_ref}")
  elif [[ "${PUSH}" -eq 0 ]]; then
    args+=(-t "ci-${profile}:local")
  fi
  printf 'Building %s:%s for %s\n' "${image}" "${version}" "${PLATFORMS}"
  "${DOCKER_BIN}" "${args[@]}" "${ROOT}"
}

base_version="$(version_for "${BASE_PROFILE}")"
base_image="$(image_for "${BASE_PROFILE}")"
base_ref="${BASE_IMAGE:-${base_image}:${base_version}}"

# What this run actually builds. A derived-only run consumes a base that was
# published earlier, so on PUSH=1 that base must be named by an immutable
# digest — a mutable version tag can be re-pointed between runs.
builds_base=0
derived_selected=0
for profile in "${SELECTED[@]}"; do
  if [[ "${profile}" == "${BASE_PROFILE}" ]]; then
    builds_base=1
  elif is_derived_runner_profile "${profile}"; then
    derived_selected=1
  fi
done

# Fail closed BEFORE the first build or push:
# - a derived-only publish needs an explicit digest-pinned BASE_IMAGE;
# - semantic versions are immutable, so every selected vX.Y.Z tag is
#   preflighted up front and an existing tag aborts the run — a late
#   collision must never leave a partially published set behind.
if [[ "${PUSH}" -eq 1 ]]; then
  if [[ "${builds_base}" -eq 0 && "${derived_selected}" -eq 1 ]]; then
    [[ -n "${BASE_IMAGE:-}" ]] || die "publishing '${PROFILE}' with PUSH=1 does not build the ${BASE_PROFILE} image; pass BASE_IMAGE pinned to an immutable digest (ci-${BASE_PROFILE}@sha256:<64 hex>)"
    is_digest_pinned "${base_ref}" || die "BASE_IMAGE must be digest-pinned (@sha256:<64 hex>) when publishing '${PROFILE}' without building the base (got '${base_ref}')"
  fi
  # Capture both output and status for every selected tag before building
  # anything. Buildx's ordinary resolution errors exit 1; any other nonzero
  # status is never absence, even if its text resembles a not-found error.
  for profile in "${SELECTED[@]}"; do
    version="$(version_for "${profile}")"
    image="$(image_for "${profile}")"
    inspect_ref="${image}:${version}"
    inspect_status=0
    inspect_output="$("${DOCKER_BIN}" buildx imagetools inspect "${inspect_ref}" 2>&1)" || inspect_status=$?
    if [[ "${inspect_status}" -eq 0 ]]; then
      if [[ -z "${inspect_output//[[:space:]]/}" ]]; then
        inspect_output='<no inspect output>'
      fi
      die "refusing to overwrite the existing tag ${inspect_ref}; bump the profile VERSION (bash scripts/ci-images/version.sh ${profile} patch --write) and re-run; inspect output: ${inspect_output}"
    fi
    if [[ "${inspect_status}" -eq 1 ]] && is_absent_inspect_error "${inspect_output}" "${inspect_ref}"; then
      continue
    fi
    printf 'error: cannot preflight %s: imagetools inspect exited %s; refusing to treat the response as tag absence\n' "${inspect_ref}" "${inspect_status}" >&2
    if [[ -n "${inspect_output//[[:space:]]/}" ]]; then
      printf '%s\n' "${inspect_output}" >&2
    else
      printf '<no inspect output>\n' >&2
    fi
    exit 1
  done
fi

# Build the foundation first whenever it is part of the requested set. Derived
# images consume its digest on publish, or its local tag during validation.
if [[ "${builds_base}" -eq 1 ]]; then
  build_one "${BASE_PROFILE}" ""
  if [[ "${PUSH}" -eq 1 ]]; then
    if [[ "${derived_selected}" -eq 1 ]]; then
      # Fail closed: a pushed derived image must be built FROM the exact
      # manifest this run pushed, never from a mutable version tag.
      digest=""
      if [[ -f "${TMP}/${BASE_PROFILE}.json" ]]; then
        digest="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("containerimage.digest", ""))' "${TMP}/${BASE_PROFILE}.json" 2>/dev/null || true)"
      fi
      is_sha256_digest "${digest}" || die "the ${BASE_PROFILE} build reported no valid image digest ('${digest}'); refusing to derive pushed images from a mutable base tag"
      base_ref="${base_image}@${digest}"
    fi
  else
    base_ref="ci-${BASE_PROFILE}:local"
  fi
fi

for profile in "${SELECTED[@]}"; do
  if [[ "${profile}" == "${BASE_PROFILE}" ]]; then
    continue
  fi
  if is_derived_runner_profile "${profile}"; then
    build_one "${profile}" "${base_ref}"
  else
    build_one "${profile}" ""
  fi
done

# This is deliberately a separate phase: a failed selected image must not move
# latest to a partially published set. imagetools copies the exact manifest.
if [[ "${PUSH}" -eq 1 ]]; then
  for profile in "${SELECTED[@]}"; do
    version="$(version_for "${profile}")"
    image="$(image_for "${profile}")"
    printf 'Publishing %s:latest from %s:%s\n' "${image}" "${image}" "${version}"
    "${DOCKER_BIN}" buildx imagetools create \
      --tag "${image}:latest" "${image}:${version}"
  done
fi
