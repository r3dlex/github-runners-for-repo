#!/usr/bin/env bash
# install-runner-health-dispatch.sh — install the 15-minute heartbeat dispatcher.
#
# Idempotent. Never stops actions.runner.* services. SANDBOX=1 confines
# writes to SANDBOX_ROOT, refuses live paths after canonicalising them, and
# does not enable the timer.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="${ROOT}/scripts/dispatch-runner-health.sh"
INSTALL_PATH="${INSTALL_PATH:-/usr/local/bin/dispatch-runner-health.sh}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
ENV_FILE="${ENV_FILE:-/etc/runner-health-dispatch.env}"
SERVICE_USER="${SERVICE_USER:-}"
SANDBOX="${SANDBOX:-0}"
SANDBOX_ROOT="${SANDBOX_ROOT:-${TMPDIR:-/tmp}/install-runner-health-dispatch-sandbox}"

die() { echo "$*" >&2; exit 1; }

# Resolve ., .., and symlinks. A missing tail is kept lexically after the
# deepest existing parent, so a sandbox path cannot hide a live target
# behind a symlink or a .. component.
canonicalize() {
  local input="$1" rest part head="/" next
  case "$input" in
    /*) ;;
    *) input="$PWD/$input" ;;
  esac
  rest="${input#/}"
  while [ -n "$rest" ]; do
    case "$rest" in
      */*) part="${rest%%/*}"; rest="${rest#*/}" ;;
      *) part="$rest"; rest="" ;;
    esac
    case "$part" in
      "" | .) continue ;;
      ..)
        head="$(dirname -- "$head")"
        [ -n "$head" ] || head="/"
        if [ -d "$head" ]; then
          head="$(cd -- "$head" && pwd -P)"
        fi
        continue
        ;;
    esac
    if [ "$head" = "/" ]; then next="/$part"; else next="$head/$part"; fi
    if [ -L "$next" ] || [ -d "$next" ]; then
      head="$(cd -- "$next" && pwd -P)"
    else
      head="$next"
    fi
  done
  printf '%s' "$head"
}

refuse_live() {
  local path="$1" resolved
  resolved="$(canonicalize "$path")"
  case "$resolved" in
    /usr/local/bin|/usr/local/bin/*|/etc/systemd/system|/etc/systemd/system/*|/etc/runner-health-dispatch.env|/run/systemd/system|/run/systemd/system/*|/usr/lib/systemd/system|/usr/lib/systemd/system/*|/lib/systemd/system|/lib/systemd/system/*)
      die "sandbox refused live path: $path -> $resolved"
      ;;
  esac
}

if [ "$SANDBOX" = 1 ]; then
  INSTALL_PATH="${SANDBOX_ROOT}/dispatch-runner-health.sh"
  UNIT_DIR="${SANDBOX_ROOT}/systemd"
  ENV_FILE="${SANDBOX_ROOT}/runner-health-dispatch.env"
  refuse_live "$SANDBOX_ROOT"
  refuse_live "$INSTALL_PATH"
  refuse_live "$UNIT_DIR"
  refuse_live "$ENV_FILE"
  sandbox_resolved="$(canonicalize "$SANDBOX_ROOT")"
  for target in "$INSTALL_PATH" "$UNIT_DIR" "$ENV_FILE"; do
    resolved="$(canonicalize "$target")"
    case "$resolved" in
      "$sandbox_resolved"|"$sandbox_resolved"/*) ;;
      *) die "sandbox refused path outside SANDBOX_ROOT: $target -> $resolved" ;;
    esac
  done
  mkdir -p "$SANDBOX_ROOT"
fi

[ -f "$SRC" ] || die "missing $SRC"

if [ -z "$SERVICE_USER" ]; then
  if [ "$SANDBOX" = 1 ]; then
    SERVICE_USER="$(id -un)"
  else
    SERVICE_USER="${SUDO_USER:-$(id -un)}"
    if [ "$SERVICE_USER" = "root" ]; then
      die "refusing to run the dispatcher as root; set SERVICE_USER to a non-root account"
    fi
  fi
fi

mkdir -p "$(dirname "$INSTALL_PATH")" "$UNIT_DIR"
tmp="$(mktemp "${INSTALL_PATH}.XXXXXX")"
cp "$SRC" "$tmp"
chmod 0755 "$tmp"
mv "$tmp" "$INSTALL_PATH"

if [ ! -f "$ENV_FILE" ]; then
  umask 077
  printf '# GH_TOKEN=\n' > "$ENV_FILE"
fi
chmod 0600 "$ENV_FILE"
if id "$SERVICE_USER" >/dev/null 2>&1; then
  if [ "$(id -u)" -eq 0 ]; then
    chown "$SERVICE_USER" "$ENV_FILE" || die "cannot chown $ENV_FILE to $SERVICE_USER"
  fi
  owner="$(stat -c '%U' "$ENV_FILE" 2>/dev/null || stat -f '%Su' "$ENV_FILE")"
  if [ "$owner" != "$SERVICE_USER" ]; then
    die "$ENV_FILE is owned by $owner, not $SERVICE_USER; the dispatcher cannot read GH_TOKEN"
  fi
  if [ "$(id -un)" = "$SERVICE_USER" ]; then
    [ -r "$ENV_FILE" ] || die "$ENV_FILE is not readable by $SERVICE_USER"
  elif [ "$(id -u)" -eq 0 ]; then
    if command -v runuser >/dev/null 2>&1; then
      runuser -u "$SERVICE_USER" -- test -r "$ENV_FILE" || die "$ENV_FILE is not readable by $SERVICE_USER"
    elif command -v sudo >/dev/null 2>&1; then
      sudo -n -u "$SERVICE_USER" test -r "$ENV_FILE" || die "$ENV_FILE is not readable by $SERVICE_USER"
    else
      die "cannot verify that $SERVICE_USER can read $ENV_FILE"
    fi
  fi
else
  die "service user $SERVICE_USER does not exist"
fi

service_tmp="$(mktemp "${UNIT_DIR}/runner-health-dispatch.service.XXXXXX")"
timer_tmp="$(mktemp "${UNIT_DIR}/runner-health-dispatch.timer.XXXXXX")"
cat > "$service_tmp" <<EOF
[Unit]
Description=Dispatch the self-hosted runner-health workflow
After=network-online.target

[Service]
Type=oneshot
User=${SERVICE_USER}
EnvironmentFile=${ENV_FILE}
ExecStart=${INSTALL_PATH}
EOF
cat > "$timer_tmp" <<EOF
[Unit]
Description=Dispatch runner-health about every 15 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
AccuracySec=30s
Persistent=true

[Install]
WantedBy=timers.target
EOF
mv "$service_tmp" "${UNIT_DIR}/runner-health-dispatch.service"
mv "$timer_tmp" "${UNIT_DIR}/runner-health-dispatch.timer"

if [ "$SANDBOX" = 1 ]; then
  echo "sandbox install wrote ${INSTALL_PATH} and units under ${UNIT_DIR}"
  exit 0
fi

systemctl daemon-reload
systemctl enable --now runner-health-dispatch.timer
echo "enabled runner-health-dispatch.timer"
