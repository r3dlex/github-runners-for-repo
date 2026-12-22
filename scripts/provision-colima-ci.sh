#!/usr/bin/env bash
# provision-colima-ci.sh — stand up x64 self-hosted runner containers inside a Colima VM.
#
# Turns any Linux host (the Inspiron 7577 is the reference node) into a CI
# server node for the r3dlex org: a Colima VM sized for parallel mutation
# work, the fixed NON-ROOT runner image (see colima-ci/Dockerfile), and
# N containers with memory caps and autostart. Idempotent: safe to re-run
# on a live node — existing containers are only brought up to the desired
# caps, never recreated.
#
# The non-root contract is load-bearing and must not be weakened:
#   - the image's USER is the dedicated runner account (uid 1001);
#   - no RUNNER_ALLOW_RUNASROOT is ever set — the heartbeat's isolation
#     probe (tools/check_runner_isolation.py) fails any runner whose
#     environment carries a non-empty value, and the main CI suite fails
#     on root (the 42-failure root-image incident, see issue #47);
#   - memory caps keep one container's mutation storm from OOM-killing
#     the whole VM (the 2026-12-19 Stryker OOM on the Precision host).
#
# Usage (mint a registration token first — one token registers all N):
#   gh api -X POST /orgs/r3dlex/actions/runners/registration-token --jq .token
#   RUNNER_TOKEN=<token> RUNNER_START_INDEX=9 ./scripts/provision-colima-ci.sh
#
# Knobs (environment):
#   GITHUB_ORG             org slug the runners register into        (default r3dlex)
#   IMAGE_TAG              image the containers run                     (github-runner-linux-x64:2.338.2-nonroot)
#   COLIMA_CPU/…_MEMORY/…_DISK  VM sizing                               (6 / 24 / 100)
#   RUNNER_COUNT           containers to run                            (default 4)
#   RUNNER_NAME_PREFIX     container and runner name prefix              (r3dlex-linux-x64-)
#   RUNNER_START_INDEX     first suffix; number CONTINUES the org's     (required)
#                          existing runners so names stay unique
#   RUNNER_LABELS          custom labels at registration                (ubuntu-latest)
#                          NOTE: leave r3dlex-org OFF until André says
#                          otherwise — superman's merge-ready gates route
#                          on that label, and container nodes are kept out
#                          of the approved set on purpose (12-22 decision).
#   RUNNER_TOKEN           org registration token (required only when
#                          a container does not exist yet)
#   CONTAINER_MEMORY / _SWAP per-container caps                        (6g / 8g)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

GITHUB_ORG="${GITHUB_ORG:-r3dlex}"
IMAGE_TAG="${IMAGE_TAG:-github-runner-linux-x64:2.338.2-nonroot}"
COLIMA_CPU="${COLIMA_CPU:-6}"
COLIMA_MEMORY="${COLIMA_MEMORY:-24}"
COLIMA_DISK="${COLIMA_DISK:-100}"
RUNNER_COUNT="${RUNNER_COUNT:-4}"
RUNNER_NAME_PREFIX="${RUNNER_NAME_PREFIX:-r3dlex-linux-x64-}"
RUNNER_START_INDEX="${RUNNER_START_INDEX:?RUNNER_START_INDEX is required — the org-wide runner number of this host}"
RUNNER_LABELS="${RUNNER_LABELS:-ubuntu-latest}"
RUNNER_TOKEN="${RUNNER_TOKEN:-}"
CONTAINER_MEMORY="${CONTAINER_MEMORY:-6g}"
CONTAINER_MEMORY_SWAP="${CONTAINER_MEMORY_SWAP:-8g}"

die() { echo "::error::$*" >&2; exit 1; }

# The provisioning itself must not run as root: the containers it creates
# are non-root by construction, and a root shell here is a misconfiguration
# waiting to leak into the fleet.
[[ "$(id -u)" -ne 0 ]] || die "run as a normal user, not root"

command -v colima >/dev/null 2>&1 || die "colima is not installed (https://github.com/abiosoft/colima)"
command -v docker >/dev/null 2>&1 || die "docker CLI is not installed"
command -v systemctl >/dev/null 2>&1 || die "systemd is required for the autostart unit"

COLLIMA_DIR="$HOME/.colima/default"
COLLIMA_YAML="$COLLIMA_DIR/colima.yaml"

# --- 1. VM profile -----------------------------------------------------------
# Write a minimal config; colima merges it with its defaults. These keys
# take effect at creation time (disk/arch/runtime) or on restart
# (cpu/memory/mountType). virtiofs matters: sshfs is the classic small-file
# I/O bottleneck for git/node/deno workloads.
mkdir -p "$COLLIMA_DIR"
if [[ ! -f "$COLLIMA_YAML" ]]; then
  cat > "$COLLIMA_YAML" <<EOF
cpu: $COLIMA_CPU
memory: $COLIMA_MEMORY
disk: $COLIMA_DISK
mountType: virtiofs
EOF
  echo "wrote fresh $COLLIMA_YAML"
else
  grep -q "^mountType: virtiofs" "$COLLIMA_YAML" || echo "note: $COLLIMA_YAML exists but has no virtiofs mountType — adjust and restart colima"
  grep -q "^cpu: $COLIMA_CPU" "$COLLIMA_YAML" || echo "note: $COLLIMA_YAML exists with a different cpu value — adjust and restart colima"
fi

colima start 2>&1 | tail -3 || die "colima start failed"

# --- 2. Image ----------------------------------------------------------------
docker build -t "$IMAGE_TAG" "$SCRIPT_DIR/colima-ci"

# --- 3. Containers -----------------------------------------------------------
needs_token=0
for ((i = 0; i < RUNNER_COUNT; i++)); do
  idx=$((RUNNER_START_INDEX + i))
  name="${RUNNER_NAME_PREFIX}${idx}"
  if docker ps -a --format '{{.Names}}' | grep -qx "$name"; then
    echo "container $name exists — bringing memory caps to $CONTAINER_MEMORY/$CONTAINER_MEMORY_SWAP"
    docker update --memory "$CONTAINER_MEMORY" --memory-swap "$CONTAINER_MEMORY_SWAP" "$name"
    continue
  fi
  needs_token=1
done

if [[ "$needs_token" -eq 1 ]]; then
  [[ -n "$RUNNER_TOKEN" ]] || die "RUNNER_TOKEN is required to register new containers (mint one with: gh api -X POST /orgs/$GITHUB_ORG/actions/runners/registration-token --jq .token)"
fi

for ((i = 0; i < RUNNER_COUNT; i++)); do
  idx=$((RUNNER_START_INDEX + i))
  name="${RUNNER_NAME_PREFIX}${idx}"
  docker ps -a --format '{{.Names}}' | grep -qx "$name" && continue
  echo "launching container $name ($IMAGE_TAG)"
  docker run -d --name "$name" --restart unless-stopped \
    --memory "$CONTAINER_MEMORY" --memory-swap "$CONTAINER_MEMORY_SWAP" \
    -e RUNNER_URL="https://github.com/$GITHUB_ORG" \
    -e RUNNER_TOKEN="$RUNNER_TOKEN" \
    -e RUNNER_NAME="$name" \
    -e RUNNER_LABELS="$RUNNER_LABELS" \
    "$IMAGE_TAG"
done

# --- 4. Autostart after host reboot ------------------------------------------
UNIT="$HOME/.config/systemd/user/colima.service"
if [[ ! -f "$UNIT" ]]; then
  mkdir -p "$(dirname "$UNIT")"
  cat > "$UNIT" <<EOF
[Unit]
Description=Colima container runtime for the CI runner fleet
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$(command -v colima) start

[Install]
WantedBy=Default.target
EOF
fi
systemctl --user enable --now colima.service 2>/dev/null || true

echo "---- fleet on this host ----"
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}'
echo "verify online at: https://github.com/orgs/$GITHUB_ORG/settings/actions/runners"
