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

# Collapse . and .. without touching the filesystem. A missing component
# must not keep a later .. from being resolved.
lexical_path() {
  local input="$1" rest part joined="" item
  local -a stack=()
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
      "" | .) ;;
      ..)
        if [ "${#stack[@]}" -gt 0 ]; then
          stack=("${stack[@]:0:${#stack[@]}-1}")
        fi
        ;;
      *) stack+=("$part") ;;
    esac
  done
  if [ "${#stack[@]}" -eq 0 ]; then
    printf "/"
    return
  fi
  for item in "${stack[@]}"; do
    joined="${joined}/${item}"
  done
  printf "%s" "$joined"
}

# Resolve one pass. Existing directories are resolved physically; a
# symlink is resolved through its target even when that target is missing.
canonicalize_once() {
  local input="$1" depth="$2" rest part head="/" next target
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
        if [ -d "$head" ] || [ -L "$head" ]; then
          head="$(cd -- "$head/.." 2>/dev/null && pwd -P)" || head="$(dirname -- "$head")"
          [ -n "$head" ] || head="/"
          continue
        fi
        if [ -n "$rest" ]; then
          lexical_path "${head%/}/../$rest"
        else
          lexical_path "${head%/}/.."
        fi
        return
        ;;
    esac
    if [ "$head" = "/" ]; then next="/$part"; else next="$head/$part"; fi
    if [ -L "$next" ]; then
      target="$(readlink "$next")"
      case "$target" in
        /*) input="$target" ;;
        *) input="$(dirname -- "$next")/$target" ;;
      esac
      if [ -n "$rest" ]; then input="$input/$rest"; fi
      canonicalize "$input" "$((depth + 1))"
      return
    fi
    if [ -d "$next" ]; then
      head="$(cd -- "$next" 2>/dev/null && pwd -P)" || head="$next"
      continue
    fi
    if [ -e "$next" ]; then
      if [ -n "$rest" ]; then lexical_path "$next/$rest"; else printf "%s" "$next"; fi
      return
    fi
    if [ -n "$rest" ]; then lexical_path "$next/$rest"; else lexical_path "$next"; fi
    return
  done
  printf "%s" "$head"
}

# Repeat until the physical prefix stops growing. This catches a symlink
# exposed by collapsing a missing tail, including /etc on macOS.
canonicalize() {
  local input="$1" depth="${2:-0}" prev="" resolved="" pass
  if [ "$depth" -gt 16 ]; then
    die "too many symlinks while canonicalizing: $input"
  fi
  resolved="$input"
  for pass in 1 2 3 4; do
    prev="$resolved"
    resolved="$(canonicalize_once "$resolved" "$depth")"
    [ "$resolved" = "$prev" ] && break
  done
  printf "%s" "$resolved"
}

refuse_live() {
  local path="$1" resolved candidate
  resolved="$(canonicalize "$path")"
  for candidate in /usr/local/bin /etc/systemd/system /run/systemd/system /usr/lib/systemd/system /lib/systemd/system; do
    candidate="$(canonicalize "$candidate")"
    case "$resolved" in
      "$candidate"|"$candidate"/*)
        die "sandbox refused live path: $path -> $resolved"
        ;;
    esac
  done
  candidate="$(canonicalize /etc/runner-health-dispatch.env)"
  if [ "$resolved" = "$candidate" ]; then
    die "sandbox refused live path: $path -> $resolved"
  fi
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
