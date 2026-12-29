#!/usr/bin/env bash
# install-runner-health-dispatch.sh — install the 15-minute heartbeat dispatcher.
#
# Idempotent. Never stops actions.runner.* services. SANDBOX=1 confines
# writes to SANDBOX_ROOT, refuses live paths, and does not enable the timer.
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

refuse_live() {
  local path="$1"
  case "$path" in
    /usr/local/bin|/usr/local/bin/*|/etc/systemd/system|/etc/systemd/system/*|/etc/runner-health-dispatch.env)
      die "sandbox refused live path: $path"
      ;;
  esac
}

if [ "$SANDBOX" = 1 ]; then
  mkdir -p "$SANDBOX_ROOT"
  INSTALL_PATH="${SANDBOX_ROOT}/dispatch-runner-health.sh"
  UNIT_DIR="${SANDBOX_ROOT}/systemd"
  ENV_FILE="${SANDBOX_ROOT}/runner-health-dispatch.env"
  refuse_live "$INSTALL_PATH"
  refuse_live "$UNIT_DIR"
  refuse_live "$ENV_FILE"
fi

[ -f "$SRC" ] || die "missing $SRC"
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

if [ -z "$SERVICE_USER" ]; then
  if [ "$SANDBOX" = 1 ]; then
    SERVICE_USER="runner-health"
  else
    SERVICE_USER="${SUDO_USER:-$(id -un)}"
    if [ "$SERVICE_USER" = "root" ]; then
      die "refusing to run the dispatcher as root; set SERVICE_USER to a non-root account"
    fi
  fi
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
