#!/usr/bin/env bash
# provision-colima-ci.sh — stand up x64 self-hosted runner containers inside a Colima VM.
#
# Turns any Linux x86_64 host (the Inspiron 7577 is the reference node) into a
# CI server node for the r3dlex org: a Colima VM sized for parallel mutation
# work, the fixed NON-ROOT runner image (see colima-ci/Dockerfile), and
# N containers with memory caps and autostart. Idempotent by default: safe to
# re-run on a live node — existing containers are only brought up to the
# desired caps, never recreated or restarted unless --recreate (or
# RECREATE_CONTAINERS=1) is requested (one that is stopped is reported).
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
# unregistered container is registered by a one-shot --rm --register-only
# container fed over stdin via the bash builtin printf before starting the
# long-lived container with no RUNNER_TOKEN in its env, args, mounts, or
# docker inspect):
#   RUNNER_TOKEN="$(gh api -X POST /orgs/r3dlex/actions/runners/registration-token --jq .token)" \
#   RUNNER_START_INDEX=9 ./scripts/provision-colima-ci.sh
#
# Recreating existing containers in range (migrating pre-volume containers or
# rolling out a rebuilt image; existing registered <name>-runner state volumes
# are reused without needing RUNNER_TOKEN):
#   RUNNER_TOKEN="$(gh api -X POST /orgs/r3dlex/actions/runners/registration-token --jq .token)" \
#   RUNNER_START_INDEX=5 ./scripts/provision-colima-ci.sh --recreate
#
# Flags & knobs (environment):
#   --recreate / RECREATE_CONTAINERS=1
#                          remove and recreate target containers in range (0)
#   GITHUB_ORG             org slug the runners register into        (default r3dlex)
#   IMAGE_TAG              image the containers run                     (github-runner-linux-x64:2.338.2-nonroot)
#   COLIMA_DIR             profile directory override                   (~/.colima/default if ~/.colima exists,
#                                                                        else ${XDG_CONFIG_HOME:-~/.config}/colima/default)
#   COLIMA_CPU/…_MEMORY/…_DISK  VM sizing                               (6 / 24 / 100)
#   COLIMA_MOUNT_TYPE      volume mount driver: sshfs, 9p, virtiofs     (sshfs on Linux QEMU x86_64)
#   RUNNER_COUNT           containers to run                            (default 4)
#   RUNNER_NAME_PREFIX     container and runner name prefix              (r3dlex-linux-x64-)
#   RUNNER_START_INDEX     first suffix; number CONTINUES the org's     (required)
#                          existing runners so names stay unique
#   RUNNER_LABELS          custom labels at registration                (ubuntu-latest)
#                          NOTE: leave r3dlex-org OFF until André says
#                          otherwise — superman's merge-ready gates route
#                          on that label, and container nodes are kept out
#                          of the approved set on purpose (12-22 decision).
#   RUNNER_TOKEN           org registration token (required when any
#                          target container lacks a registered volume)
#   CONTAINER_MEMORY / _SWAP per-container caps                        (6g / 8g)

set -euo pipefail

_runner_token="${RUNNER_TOKEN:-}"
_runner_token="${_runner_token%$'\r'}"
unset RUNNER_TOKEN

die() { echo "::error::$*" >&2; exit 1; }
usage() { echo "usage: $(basename "$0") [--recreate]" >&2; }

strip_trailing_slashes() {
  local p="$1"
  while [[ "$p" == */ && "$p" != "/" ]]; do
    p="${p%/}"
  done
  printf '%s\n' "$p"
}

tmp_file=""
cleanup_tmp_file() {
  local rc=$?
  if [[ -n "${tmp_file:-}" ]]; then
    rm -f "$tmp_file"
  fi
  return "$rc"
}
trap cleanup_tmp_file EXIT

recreate=0
case "${RECREATE_CONTAINERS:-}" in
  "" | 0) recreate=0 ;;
  1) recreate=1 ;;
  *) die "RECREATE_CONTAINERS must be 0 or 1 (got '${RECREATE_CONTAINERS}')" ;;
esac

while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --recreate)
      recreate=1
      shift
      ;;
    *)
      usage
      die "unknown argument: $1"
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The provisioning itself must not run as root: the containers it creates
# are non-root by construction, and a root shell here is a misconfiguration
# waiting to leak into the fleet.
[[ "$(id -u)" -ne 0 ]] || die "run as a normal user, not root"

[[ "$(uname -m)" == "x86_64" ]] || die "unsupported host architecture '$(uname -m)' — this script builds an x86_64 runner image (actions-runner linux-x64 and gh linux_amd64)"
[[ -n "${HOME:-}" && "$HOME" == /* ]] || die "HOME must be set to an absolute path"
if [[ -n "${XDG_CONFIG_HOME:-}" ]]; then
  [[ "$XDG_CONFIG_HOME" == /* ]] || die "XDG_CONFIG_HOME must be an absolute path (got '$XDG_CONFIG_HOME')"
  XDG_CONFIG_HOME="$(strip_trailing_slashes "$XDG_CONFIG_HOME")"
  [[ "$XDG_CONFIG_HOME" != "/" ]] || die "XDG_CONFIG_HOME must not be /"
fi
if [[ -n "${COLIMA_DIR:-}" ]]; then
  [[ "$COLIMA_DIR" == /* ]] || die "COLIMA_DIR must be an absolute path (got '$COLIMA_DIR')"
  COLIMA_DIR="$(strip_trailing_slashes "$COLIMA_DIR")"
  [[ "$COLIMA_DIR" != "/" ]] || die "COLIMA_DIR must not be /"
fi

GITHUB_ORG="${GITHUB_ORG:-r3dlex}"
IMAGE_TAG="${IMAGE_TAG:-github-runner-linux-x64:2.338.2-nonroot}"
COLIMA_CPU="${COLIMA_CPU:-6}"
COLIMA_MEMORY="${COLIMA_MEMORY:-24}"
COLIMA_DISK="${COLIMA_DISK:-100}"
COLIMA_MOUNT_TYPE="${COLIMA_MOUNT_TYPE:-sshfs}"
RUNNER_COUNT="${RUNNER_COUNT:-4}"
RUNNER_NAME_PREFIX="${RUNNER_NAME_PREFIX:-r3dlex-linux-x64-}"
RUNNER_START_INDEX="${RUNNER_START_INDEX:?RUNNER_START_INDEX is required — the org-wide runner number of this host}"
RUNNER_LABELS="${RUNNER_LABELS:-ubuntu-latest}"
CONTAINER_MEMORY="${CONTAINER_MEMORY:-6g}"
CONTAINER_MEMORY_SWAP="${CONTAINER_MEMORY_SWAP:-8g}"

[[ "$COLIMA_CPU" =~ ^[1-9][0-9]*$ ]] || die "COLIMA_CPU must be a positive integer (got '$COLIMA_CPU')"
[[ "$COLIMA_MEMORY" =~ ^[1-9][0-9]*$ ]] || die "COLIMA_MEMORY must be a positive integer (got '$COLIMA_MEMORY')"
[[ "$COLIMA_DISK" =~ ^[1-9][0-9]*$ ]] || die "COLIMA_DISK must be a positive integer (got '$COLIMA_DISK')"
case "$COLIMA_MOUNT_TYPE" in
  sshfs | 9p | virtiofs) ;;
  *) die "COLIMA_MOUNT_TYPE must be one of sshfs, 9p, virtiofs (got '$COLIMA_MOUNT_TYPE')" ;;
esac
[[ "$RUNNER_COUNT" =~ ^[0-9]+$ ]] || die "RUNNER_COUNT must be a non-negative integer (got '$RUNNER_COUNT')"
[[ "$RUNNER_START_INDEX" =~ ^[0-9]+$ ]] || die "RUNNER_START_INDEX must be a non-negative integer (got '$RUNNER_START_INDEX')"
[[ "$RUNNER_NAME_PREFIX" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || die "RUNNER_NAME_PREFIX must be a valid container name prefix (got '$RUNNER_NAME_PREFIX')"

command -v colima >/dev/null 2>&1 || die "colima is not installed (https://github.com/abiosoft/colima)"
command -v docker >/dev/null 2>&1 || die "docker CLI is not installed"
command -v systemctl >/dev/null 2>&1 || die "systemd is required for the autostart unit"

# Match Colima v0.10+ config directory resolution so provisioning never creates
# ~/.colima on an XDG host (which would make Colima ignore $XDG_CONFIG_HOME and
# shadow an existing ~/.config/colima/default profile):
#   1. explicit COLIMA_DIR env override;
#   2. legacy $HOME/.colima/default when $HOME/.colima already exists;
#   3. ${XDG_CONFIG_HOME:-$HOME/.config}/colima/default otherwise.
xdg_config_home="$(strip_trailing_slashes "${XDG_CONFIG_HOME:-$HOME/.config}")"
if [[ -z "${COLIMA_DIR:-}" ]]; then
  if [[ -e "$HOME/.colima" || -L "$HOME/.colima" ]]; then
    COLIMA_DIR="$HOME/.colima/default"
  else
    COLIMA_DIR="${xdg_config_home}/colima/default"
  fi
fi
COLIMA_YAML="$COLIMA_DIR/colima.yaml"

# --- 1. VM profile -----------------------------------------------------------
# Write a minimal config; colima merges it with its defaults. These keys
# take effect at creation time (disk/arch/runtime) or on restart
# (cpu/memory/mountType). Linux QEMU x86_64 uses sshfs by default (virtiofs is
# macOS vz-only).
mkdir -p "$COLIMA_DIR"
if [[ ! -f "$COLIMA_YAML" ]]; then
  tmp_file="$(mktemp "$COLIMA_DIR/.colima.yaml.XXXXXX")"
  cat > "$tmp_file" <<EOF
cpu: $COLIMA_CPU
memory: $COLIMA_MEMORY
disk: $COLIMA_DISK
mountType: $COLIMA_MOUNT_TYPE
EOF
  chmod 0644 "$tmp_file"
  mv -f -- "$tmp_file" "$COLIMA_YAML"
  tmp_file=""
  echo "wrote fresh $COLIMA_YAML"
else
  grep -qE "^mountType:[[:space:]]*(${COLIMA_MOUNT_TYPE}|\"${COLIMA_MOUNT_TYPE}\"|'${COLIMA_MOUNT_TYPE}')([[:space:]]+(#.*)?)?$" "$COLIMA_YAML" ||
    echo "note: $COLIMA_YAML exists with a different mountType value (want ${COLIMA_MOUNT_TYPE}) — adjust and restart colima"
  grep -qE "^cpu:[[:space:]]*${COLIMA_CPU}([[:space:]]+(#.*)?)?$" "$COLIMA_YAML" ||
    echo "note: $COLIMA_YAML exists with a different cpu value (want ${COLIMA_CPU}) — adjust and restart colima"
  grep -qE "^memory:[[:space:]]*${COLIMA_MEMORY}([[:space:]]+(#.*)?)?$" "$COLIMA_YAML" ||
    echo "note: $COLIMA_YAML exists with a different memory value (want ${COLIMA_MEMORY}) — adjust and restart colima"
  grep -qE "^disk:[[:space:]]*${COLIMA_DISK}([[:space:]]+(#.*)?)?$" "$COLIMA_YAML" ||
    echo "note: $COLIMA_YAML exists with a different disk value (want ${COLIMA_DISK}) — disk only applies at VM creation time"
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
has_volume() { docker volume inspect "$1" >/dev/null 2>&1; }

launch_names=()
for ((i = 0; i < 10#$RUNNER_COUNT; i++)); do
  idx=$((10#$RUNNER_START_INDEX + i))
  name="${RUNNER_NAME_PREFIX}${idx}"
  if has_container "$name" && [[ "$recreate" -eq 0 ]]; then
    echo "container $name exists — bringing memory caps to $CONTAINER_MEMORY/$CONTAINER_MEMORY_SWAP"
    docker update --memory "$CONTAINER_MEMORY" --memory-swap "$CONTAINER_MEMORY_SWAP" "$name"
    if [[ "$(docker inspect -f '{{.State.Running}}' "$name")" != "true" ]]; then
      echo "note: $name exists but is not running — start it with: docker start $name"
    fi
    continue
  fi
  launch_names+=("$name")
done

has_token=0
if [[ -n "${_runner_token//[[:space:]]/}" ]]; then
  has_token=1
fi

if [[ "${#launch_names[@]}" -gt 0 ]]; then
  # Fail fast BEFORE stopping or removing any running container if registration
  # will be required and RUNNER_TOKEN is missing or blank.
  if [[ "$has_token" -eq 0 ]]; then
    missing_volumes=()
    for name in "${launch_names[@]}"; do
      if ! has_volume "${name}-runner"; then
        missing_volumes+=("$name")
      fi
    done
    if [[ "${#missing_volumes[@]}" -gt 0 ]]; then
      die "RUNNER_TOKEN is required to register containers without an existing state volume (${missing_volumes[*]}) — mint one with: gh api -X POST /orgs/$GITHUB_ORG/actions/runners/registration-token --jq .token"
    fi
    # Every target volume exists; verify each carries .runner before removing
    # any live container during --recreate.
    for name in "${launch_names[@]}"; do
      vol="${name}-runner"
      docker run --rm -i \
        -e "RUNNER_URL=https://github.com/$GITHUB_ORG" \
        -e "RUNNER_NAME=$name" \
        -e "RUNNER_LABELS=$RUNNER_LABELS" \
        -v "$vol:/home/runner/actions-runner" \
        "$IMAGE_TAG" --register-only </dev/null ||
        die "volume $vol for $name is not registered — mint RUNNER_TOKEN with: gh api -X POST /orgs/$GITHUB_ORG/actions/runners/registration-token --jq .token"
    done
  fi

  for name in "${launch_names[@]}"; do
    vol="${name}-runner"
    if has_container "$name"; then
      echo "removing existing container $name for recreate"
      docker rm -f "$name"
    fi
    if [[ "$has_token" -eq 1 ]]; then
      echo "registering container $name ($IMAGE_TAG) via one-shot stdin container"
      # Register in a short-lived --rm container fed over stdin (printf is a bash
      # builtin), so RUNNER_TOKEN never enters host argv, docker inspect, or the
      # long-lived container's /proc/1/environ where jobs could read it. When
      # $vol already carries .runner, --register-only exits 0 idempotently.
      # To force a fresh re-registration after deleting the runner on GitHub,
      # remove both the container and its state volume:
      #   docker rm -f "$name" && docker volume rm "$vol"
      printf '%s\n' "$_runner_token" | docker run --rm -i \
        -e "RUNNER_URL=https://github.com/$GITHUB_ORG" \
        -e "RUNNER_NAME=$name" \
        -e "RUNNER_LABELS=$RUNNER_LABELS" \
        -v "$vol:/home/runner/actions-runner" \
        "$IMAGE_TAG" --register-only
    fi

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
UNIT="${xdg_config_home%/}/systemd/user/colima.service"
unit_dir="$(dirname "$UNIT")"
mkdir -p "$unit_dir"
colima_bin="$(command -v colima)"
tmp_file="$(mktemp "$unit_dir/.colima.service.XXXXXX")"
# No After=/Wants= on network-online.target: that is a system target, and
# a user unit cannot depend on it. colima start waits for the network
# itself.
cat > "$tmp_file" <<EOF
[Unit]
Description=Colima container runtime for the CI runner fleet

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$colima_bin start

[Install]
WantedBy=default.target
EOF
unit_existed=0
if [[ -e "$UNIT" || -L "$UNIT" ]]; then
  unit_existed=1
fi
unit_changed=0
if [[ ! -f "$UNIT" || -L "$UNIT" ]] || ! cmp -s "$tmp_file" "$UNIT"; then
  chmod 0644 "$tmp_file"
  mv -f -- "$tmp_file" "$UNIT"
  tmp_file=""
  unit_changed=1
  if [[ "$unit_existed" -eq 1 ]]; then
    echo "updated existing $UNIT"
  else
    echo "wrote fresh $UNIT"
  fi
else
  rm -f "$tmp_file"
  tmp_file=""
fi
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
