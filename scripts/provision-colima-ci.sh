#!/usr/bin/env bash
# provision-colima-ci.sh — stand up x64 self-hosted runner containers inside a Colima VM.
#
# Turns any Linux host (the Inspiron 7577 is the reference node) into a CI
# server node for the r3dlex org: a Colima VM sized for parallel mutation
# work, the fixed NON-ROOT runner image (see colima-ci/Dockerfile), and
# N containers with memory caps and autostart. Idempotent: safe to re-run
# on a live node — existing containers are only brought up to the desired
# caps, never recreated or restarted (one that is stopped is reported).
#
# The non-root contract is load-bearing and must not be weakened:
#   - the image's USER is the dedicated runner account (uid 1001);
#   - no RUNNER_ALLOW_RUNASROOT is ever set — the heartbeat's isolation
#     probe (tools/check_runner_isolation.py) fails any runner whose
#     environment carries a non-empty value, and the main CI suite fails
#     on root (the 42-failure root-image incident, see issue #58);
#   - memory caps keep one container's mutation storm from OOM-killing
#     the whole VM (the 2026-12-19 Stryker OOM on the Precision host).
#
# Usage (mint a registration token first — one token registers all N; the
# command substitution keeps it out of shell history and host argv, and each
# new container is registered by a one-shot --rm --register-only container fed
# over stdin via the bash builtin printf before starting the long-lived
# container with no RUNNER_TOKEN in its env, args, mounts, or docker inspect):
#   RUNNER_TOKEN="$(gh api -X POST /orgs/r3dlex/actions/runners/registration-token --jq .token)" \
#   RUNNER_START_INDEX=9 ./scripts/provision-colima-ci.sh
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
_runner_token="${RUNNER_TOKEN:-}"
unset RUNNER_TOKEN
CONTAINER_MEMORY="${CONTAINER_MEMORY:-6g}"
CONTAINER_MEMORY_SWAP="${CONTAINER_MEMORY_SWAP:-8g}"

die() { echo "::error::$*" >&2; exit 1; }

# The provisioning itself must not run as root: the containers it creates
# are non-root by construction, and a root shell here is a misconfiguration
# waiting to leak into the fleet.
[[ "$(id -u)" -ne 0 ]] || die "run as a normal user, not root"

[[ "$(uname -m)" == "x86_64" ]] || die "unsupported host architecture '$(uname -m)' — this script builds an x86_64 runner image (actions-runner linux-x64 and gh linux_amd64)"
[[ "$RUNNER_COUNT" =~ ^[0-9]+$ ]] || die "RUNNER_COUNT must be a non-negative integer (got '$RUNNER_COUNT')"
[[ "$RUNNER_START_INDEX" =~ ^[0-9]+$ ]] || die "RUNNER_START_INDEX must be a non-negative integer (got '$RUNNER_START_INDEX')"

command -v colima >/dev/null 2>&1 || die "colima is not installed (https://github.com/abiosoft/colima)"
command -v docker >/dev/null 2>&1 || die "docker CLI is not installed"
command -v systemctl >/dev/null 2>&1 || die "systemd is required for the autostart unit"

COLIMA_DIR="$HOME/.colima/default"
COLIMA_YAML="$COLIMA_DIR/colima.yaml"

# --- 1. VM profile -----------------------------------------------------------
# Write a minimal config; colima merges it with its defaults. These keys
# take effect at creation time (disk/arch/runtime) or on restart
# (cpu/memory/mountType). virtiofs matters: sshfs is the classic small-file
# I/O bottleneck for git/node/deno workloads.
mkdir -p "$COLIMA_DIR"
if [[ ! -f "$COLIMA_YAML" ]]; then
  cat > "$COLIMA_YAML" <<EOF
cpu: $COLIMA_CPU
memory: $COLIMA_MEMORY
disk: $COLIMA_DISK
mountType: virtiofs
EOF
  echo "wrote fresh $COLIMA_YAML"
else
  grep -qxF "mountType: virtiofs" "$COLIMA_YAML" || echo "note: $COLIMA_YAML exists but has no virtiofs mountType — adjust and restart colima"
  grep -qxF "cpu: ${COLIMA_CPU}" "$COLIMA_YAML" || echo "note: $COLIMA_YAML exists with a different cpu value (want ${COLIMA_CPU}) — adjust and restart colima"
  grep -qxF "memory: ${COLIMA_MEMORY}" "$COLIMA_YAML" || echo "note: $COLIMA_YAML exists with a different memory value (want ${COLIMA_MEMORY}) — adjust and restart colima"
  grep -qxF "disk: ${COLIMA_DISK}" "$COLIMA_YAML" || echo "note: $COLIMA_YAML exists with a different disk value (want ${COLIMA_DISK}) — disk only applies at VM creation time"
fi

# The start is the one step whose failure output matters most (VM sizing,
# runtime, mounts), so it is captured whole and only trimmed when it worked.
if ! colima_output="$(colima start 2>&1)"; then
  printf '%s\n' "$colima_output" >&2
  die "colima start failed"
fi
printf '%s\n' "$colima_output" | tail -3

# --- 2. Image ----------------------------------------------------------------
docker build -t "$IMAGE_TAG" "$SCRIPT_DIR/colima-ci"

# --- 3. Containers -----------------------------------------------------------
# The name list is read once and matched here-string, not through a pipe: under
# pipefail a `docker ps | grep -q` that matches early can report docker's
# SIGPIPE instead of the match, and a container would be taken for missing.
existing="$(docker ps -a --format '{{.Names}}')"
has_container() { grep -qxF -- "$1" <<<"$existing"; }

missing_names=()
for ((i = 0; i < 10#$RUNNER_COUNT; i++)); do
  idx=$((10#$RUNNER_START_INDEX + i))
  name="${RUNNER_NAME_PREFIX}${idx}"
  if has_container "$name"; then
    echo "container $name exists — bringing memory caps to $CONTAINER_MEMORY/$CONTAINER_MEMORY_SWAP"
    docker update --memory "$CONTAINER_MEMORY" --memory-swap "$CONTAINER_MEMORY_SWAP" "$name"
    if [[ "$(docker inspect -f '{{.State.Running}}' "$name")" != "true" ]]; then
      echo "note: $name exists but is not running — start it with: docker start $name"
    fi
    continue
  fi
  missing_names+=("$name")
done

if [[ "${#missing_names[@]}" -gt 0 ]]; then
  [[ -n "$_runner_token" ]] || die "RUNNER_TOKEN is required to register new containers (mint one with: gh api -X POST /orgs/$GITHUB_ORG/actions/runners/registration-token --jq .token)"

  for name in "${missing_names[@]}"; do
    vol="${name}-runner"
    echo "registering container $name ($IMAGE_TAG) via one-shot stdin container"
    # Register in a short-lived --rm container fed over stdin (printf is a bash
    # builtin), so RUNNER_TOKEN never enters host argv, docker inspect, or the
    # long-lived container's /proc/1/environ where jobs could read it.
    # To force a fresh re-registration after deleting the runner on GitHub,
    # remove both the container and its state volume:
    #   docker rm -f "$name" && docker volume rm "$vol"
    printf '%s\n' "$_runner_token" | docker run --rm -i \
      -e "RUNNER_URL=https://github.com/$GITHUB_ORG" \
      -e "RUNNER_NAME=$name" \
      -e "RUNNER_LABELS=$RUNNER_LABELS" \
      -v "$vol:/home/runner/actions-runner" \
      "$IMAGE_TAG" --register-only

    echo "launching container $name ($IMAGE_TAG)"
    # --init: a PID 1 that forwards SIGTERM and reaps the zombies jobs leave
    # behind. No RUNNER_TOKEN is passed in env, args, mounts, or docker inspect.
    docker run -d --name "$name" --restart unless-stopped --init \
      --memory "$CONTAINER_MEMORY" --memory-swap "$CONTAINER_MEMORY_SWAP" \
      -v "$vol:/home/runner/actions-runner" \
      "$IMAGE_TAG"
  done
fi
unset _runner_token

# --- 4. Autostart after host reboot ------------------------------------------
# A user manager only exists once the user logs in — or always, when
# lingering is on for the account. Without it this unit never runs at boot,
# so the script says so instead of reporting an autostart that is not there.
UNIT="$HOME/.config/systemd/user/colima.service"
unit_dir="$(dirname "$UNIT")"
mkdir -p "$unit_dir"
colima_bin="$(command -v colima)"
unit_tmp="$(mktemp "$unit_dir/.colima.service.XXXXXX")"
cleanup_unit_tmp() { [[ -n "${unit_tmp:-}" ]] && rm -f "$unit_tmp"; }
trap cleanup_unit_tmp EXIT
# No After=/Wants= on network-online.target: that is a system target, and
# a user unit cannot depend on it. colima start waits for the network
# itself.
cat > "$unit_tmp" <<EOF
[Unit]
Description=Colima container runtime for the CI runner fleet

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$colima_bin start

[Install]
WantedBy=default.target
EOF
unit_changed=0
if [[ ! -f "$UNIT" ]] || ! cmp -s "$unit_tmp" "$UNIT"; then
  chmod 0644 "$unit_tmp"
  mv -f -- "$unit_tmp" "$UNIT"
  unit_changed=1
else
  rm -f "$unit_tmp"
fi
trap - EXIT
if [[ "$unit_changed" -eq 1 ]]; then
  systemctl --user daemon-reload ||
    die "could not reload systemd user units after updating $UNIT"
fi
current_user="${USER:-$(id -un)}"
if [[ "$(loginctl show-user "$current_user" -p Linger --value 2>/dev/null || true)" != "yes" ]]; then
  echo "note: lingering is off for $current_user, so the unit will not start at boot until you run:"
  echo "      sudo loginctl enable-linger $current_user"
fi
systemctl --user enable --now colima.service ||
  die "could not enable the colima user unit (systemctl --user needs an active session for $current_user)"

echo "---- fleet on this host ----"
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}'
echo "verify online at: https://github.com/orgs/$GITHUB_ORG/settings/actions/runners"
