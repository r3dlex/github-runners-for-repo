#!/usr/bin/env bash
#
# install-disk-cleanup.sh — install the runner disk-cleanup routine on a
# self-hosted host and enable its timer.
#
# The Colima VM that hosts the Linux runners has a 19G root filesystem. When
# it filled up, both Linux runners went offline and jobs wedged in
# post-cleanup, starving the whole org. The routine that keeps the root
# filesystem from filling again is a small script plus two systemd units,
# driven by a 15-minute timer.
#
# This script is idempotent: it checks before it installs, so re-running it
# is safe and fast. It installs:
#
#   - /usr/local/bin/runner-disk-cleanup.sh      (from cleanup-host-disk.sh)
#   - /etc/systemd/system/runner-disk-cleanup.service
#   - /etc/systemd/system/runner-disk-cleanup.timer
#
# and enables the timer, then runs the routine once so a fresh install
# reclaims space immediately instead of waiting for the first tick.
#
# The script is installed under the name the systemd unit references
# (runner-disk-cleanup.sh); cleanup-host-disk.sh is the name it carries in
# this repository.
#
# It NEVER stops the runner services. A routine install must not take a
# runner offline: the actions.runner.* units are left running untouched, and
# only the cleanup timer is enabled. (The one-off bind-mount install did stop
# them; that was not this script's job.)
#
# ## Ownership
#
# The runner service runs as a non-root user. Anything this script leaves
# under a runner home must be owned by that user: a root-owned _work tree
# makes every job fail instantly with "Access to the path ... is denied"
# while the runner itself looks perfectly healthy (assigned, zero steps
# executed). The owning user is DERIVED from the runner home — never
# hardcoded — and the install verifies at the end that the runner user can
# actually write into the work directory. If it cannot, the install fails
# closed instead of reporting success.
#
# The runner's .path file is updated the same way scripts/provision-host.sh
# does it — the install directory is prepended so the runner service can
# resolve the routine by name.
#
# ## Sandbox mode
#
# The defaults point at the LIVE fleet: the routine goes to
# /usr/local/bin, the unit files go to /etc/systemd/system and the runner
# homes are the two Colima runners. A run that changes ONE of those knobs
# therefore mixes a sandbox value with a live one, and the mix is what
# breaks the fleet. The installer refuses to guess which of the two the
# operator meant:
#
#   - SANDBOX=1 makes the run a verification. The runner homes, the
#     install path and the unit directory are all confined to
#     SANDBOX_ROOT (default: $TMPDIR/install-disk-cleanup-sandbox);
#     anything that resolves outside it is refused with a non-zero exit
#     before a single file is touched. The timer is not enabled and the
#     routine is not started. Paths are canonicalized before the
#     check — "." and ".." count even in a component that does not
#     exist yet — and a symlink in SANDBOX_ROOT or in a write path is
#     refused rather than followed. A path that canonicalizes to a
#     live systemd directory, the live install path, or a live runner
#     home is refused even in a sandbox.
#   - Without SANDBOX, a run is either entirely LIVE (the live default
#     for all three knobs) or entirely ISOLATED (its unit files go to a
#     directory systemd does not read). A MIX is refused before anything
#     is written:
#       - the install directory changed but the runner homes did not:
#         the run would write the verification's directory into the LIVE
#         runners' .path file, and every job on them would start with a
#         dead PATH entry;
#       - the install path changed but the unit directory is still a
#         live systemd directory: the run would rewrite the LIVE
#         runner-disk-cleanup.service to execute the new path, and the
#         live timer would then fail on every tick;
#       - the unit directory is not a systemd directory but the install
#         path is still the live one: enabling the timer would enable
#         the LIVE runner-disk-cleanup.timer;
#       - host configuration (RUNNER_HOMES, HOME_DIR or DATA_MOUNT) changed
#         while the install path and unit directory stay at the live
#         defaults WITHOUT --live: an ambient or scratch override must not
#         silently rewrite the LIVE unit and start the LIVE timer. Passing
#         --live opts in explicitly for hosts whose live runner layout
#         differs from the default fleet (including RUNNER_HOMES="" on
#         Docker-only hosts) and persists those resolved values as
#         Environment= directives in runner-disk-cleanup.service.
#     The "name RUNNER_HOMES explicitly and you are fine" advice that
#     used to be in this file was wrong: naming the runner homes alone
#     leaves the unit directory and the install path live.
#   - SYSTEMD_UNIT_DIRS cannot retarget the live check. The directories
#     systemd reads are hard-coded. A non-sandbox run that sets the
#     variable is refused: it used to be the whole answer to "is this a
#     live unit directory", and setting it to a sandbox path made
#     /etc/systemd/system look non-live.
#   - The install directory is only added to a .path file when it exists
#     on disk.
#
# ## The .path file is never pruned
#
# The installer only ever PREPENDS its install directory; it never
# removes an entry. The live runners' .path carries a colon-joined line
# (/usr/games:/usr/local/games:/snap/bin) whose fragments do not exist on
# the Colima VM. A cleanup that dropped "missing" fragments — or a whole
# line because one of its fragments was missing — would silently strip
# PATH entries the runners are supposed to have. A stale entry costs a
# failed lookup; a missing one costs a broken tool. If that ever has to
# change, prune per FRAGMENT and never per line.
#
# ## Locking
#
# The routine takes the lock itself (an exclusive flock on
# /run/runner-disk-cleanup.lock), so the 15-minute
# runner-disk-cleanup.timer unit deliberately carries NO outer
# /usr/bin/flock: a unit that locks a lock it already holds deadlocks
# the timer against itself. The weekly runner-cleanup.service on the host
# is a different unit and its script takes no lock of its own, so IT
# must keep its own `flock -w 300` wrapper. Both units have to use the
# same lock file.
#
set -euo pipefail

# Umask 022 so the unit files this script writes are 0644 (systemd refuses
# world-writable unit files) and any directory it creates is 0755. The
# runner-owned trees are additionally chmod'ed explicitly below.
umask 022

log() { printf '[install-disk-cleanup] %s\n' "$*"; }

# A message that must not end up in a command substitution.
#
# `log` writes to stdout, and the functions that answer a question print
# their answer on stdout too: the caller captures it with $(...). A
# message on the same stream is captured with it, and the answer is then
# read out of the middle of a log line.
log_stderr() { printf '[install-disk-cleanup] %s\n' "$*" >&2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_SCRIPT="$SCRIPT_DIR/cleanup-host-disk.sh"

# The defaults point at the LIVE fleet. Whether the operator changed a knob
# is recorded BEFORE the defaults are applied, because "the install
# directory was changed but the runner homes were not" is exactly the
# mixed-mode run that mutates the live runners.
DEFAULT_INSTALL_PATH="/usr/local/bin/runner-disk-cleanup.sh"
DEFAULT_UNIT_DIR="/etc/systemd/system"
DEFAULT_RUNNER_HOMES="/home/redlexgilgamesh.guest/actions-runner-linux /home/redlexgilgamesh.guest/actions-runner-linux-2"

INSTALL_PATH_OVERRIDDEN=0
if [ -n "${INSTALL_PATH+x}" ]; then INSTALL_PATH_OVERRIDDEN=1; fi
UNIT_DIR_OVERRIDDEN=0
if [ -n "${UNIT_DIR+x}" ]; then UNIT_DIR_OVERRIDDEN=1; fi
RUNNER_HOMES_OVERRIDDEN=0
if [ -n "${RUNNER_HOMES+x}" ]; then RUNNER_HOMES_OVERRIDDEN=1; fi
HOME_DIR_OVERRIDDEN=0
if [ -n "${HOME_DIR+x}" ]; then HOME_DIR_OVERRIDDEN=1; fi
DATA_MOUNT_OVERRIDDEN=0
if [ -n "${DATA_MOUNT+x}" ]; then DATA_MOUNT_OVERRIDDEN=1; fi

# --force is required to overwrite a host copy of the routine that differs
# from the repo copy. --live opts in explicitly when installing onto a live
# host whose RUNNER_HOMES, HOME_DIR or DATA_MOUNT differs from the default
# fleet layout.
FORCE=0
LIVE=0
if [ "$#" -gt 0 ]; then
  _cli_args=("$@")
  _cli_i=0
  while [ "$_cli_i" -lt "${#_cli_args[@]}" ]; do
    _arg="${_cli_args[$_cli_i]}"
    case "$_arg" in
      --force) FORCE=1 ;;
      --live) LIVE=1 ;;
      --runner-homes)
        if [ $((_cli_i + 1)) -ge "${#_cli_args[@]}" ]; then
          log "ERROR: --runner-homes requires a value (pass \"\" for zero native runner homes)"
          exit 1
        fi
        _cli_i=$((_cli_i + 1))
        RUNNER_HOMES="${_cli_args[$_cli_i]}"
        RUNNER_HOMES_OVERRIDDEN=1
        ;;
      --runner-homes=*)
        RUNNER_HOMES="${_arg#*=}"
        RUNNER_HOMES_OVERRIDDEN=1
        ;;
      --home-dir)
        if [ $((_cli_i + 1)) -ge "${#_cli_args[@]}" ]; then
          log "ERROR: --home-dir requires a value"
          exit 1
        fi
        _cli_i=$((_cli_i + 1))
        HOME_DIR="${_cli_args[$_cli_i]}"
        HOME_DIR_OVERRIDDEN=1
        ;;
      --home-dir=*)
        HOME_DIR="${_arg#*=}"
        HOME_DIR_OVERRIDDEN=1
        ;;
      --data-mount)
        if [ $((_cli_i + 1)) -ge "${#_cli_args[@]}" ]; then
          log "ERROR: --data-mount requires a value"
          exit 1
        fi
        _cli_i=$((_cli_i + 1))
        DATA_MOUNT="${_cli_args[$_cli_i]}"
        DATA_MOUNT_OVERRIDDEN=1
        ;;
      --data-mount=*)
        DATA_MOUNT="${_arg#*=}"
        DATA_MOUNT_OVERRIDDEN=1
        ;;
      -h | --help)
        log "usage: $0 [--force] [--live] [--runner-homes HOMES] [--home-dir DIR] [--data-mount DIR]"
        log "  --force               overwrite a host copy of the routine that differs from"
        log "                        the repo copy (the old one is backed up next to it)"
        log "  --live                confirm a live host install when RUNNER_HOMES, HOME_DIR"
        log "                        or DATA_MOUNT differs from the default fleet layout"
        log "  --runner-homes HOMES  space-separated native runner homes, or \"\" for Docker-only"
        log "  --home-dir DIR        owner home whose caches and toolchains are swept"
        log "  --data-mount DIR      data filesystem mountpoint, or \"\" when none exists"
        exit 0
        ;;
      *)
        log "ERROR: unknown argument '$_arg' (see --help)"
        exit 1
        ;;
    esac
    _cli_i=$((_cli_i + 1))
  done
  unset _arg _cli_i _cli_args
fi

INSTALL_PATH="${INSTALL_PATH:-$DEFAULT_INSTALL_PATH}"
UNIT_DIR="${UNIT_DIR:-$DEFAULT_UNIT_DIR}"
SERVICE_UNIT="$UNIT_DIR/runner-disk-cleanup.service"
TIMER_UNIT="$UNIT_DIR/runner-disk-cleanup.timer"

# The runner directories whose .path file is updated. Same knob as the
# cleanup routine itself, so an operator points both at the same place.
# Unset RUNNER_HOMES defaults to the two fleet runners; an explicitly
# empty RUNNER_HOMES="" means zero native runner homes (Docker-only host).
#
# The list is SPACE separated: the value is split on whitespace, so a path
# that contains a space cannot be expressed here.
RUNNER_HOMES="${RUNNER_HOMES-$DEFAULT_RUNNER_HOMES}"
RUNNER_HOME_LIST=()
if [ -n "$RUNNER_HOMES" ]; then
  read -r -a RUNNER_HOME_LIST <<<"$RUNNER_HOMES"
fi
HOME_DIR="${HOME_DIR-}"
DATA_MOUNT="${DATA_MOUNT-}"

if [ "$HOME_DIR_OVERRIDDEN" = "1" ]; then
  case "$HOME_DIR" in
    *[![:space:]]*) ;;
    *)
      log "ERROR: HOME_DIR must not be empty when explicitly set."
      exit 1
      ;;
  esac
fi

# The sandbox opt-in. SANDBOX=1 turns the run into a verification that is
# confined to SANDBOX_ROOT; see the header for the contract.
SANDBOX="${SANDBOX:-0}"
case "$SANDBOX" in
  1 | true | yes | on) SANDBOX=1 ;;
  0 | false | no | off) SANDBOX=0 ;;
  *)
    log "ERROR: SANDBOX must be 0 or 1 (got '$SANDBOX')"
    exit 1
    ;;
esac
SANDBOX_ROOT="${SANDBOX_ROOT:-${TMPDIR:-/tmp}/install-disk-cleanup-sandbox}"

# Collapse "." and ".." without touching the filesystem.
#
# A missing component must not keep a later ".." from being resolved.
# /sandbox/missing/../../victim is /victim, not a path under /sandbox.
# Appending the missing tail unchanged made the string prefix check pass
# and mkdir then created the missing component and followed "..".
lexical_path() {
  local input="$1" rest part
  case "$input" in
    /*) ;;
    *) input="$PWD/$input" ;;
  esac
  local -a stack=()
  rest="${input#/}"
  while [ -n "$rest" ]; do
    case "$rest" in
      */*)
        part="${rest%%/*}"
        rest="${rest#*/}"
        ;;
      *)
        part="$rest"
        rest=""
        ;;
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
    printf '/'
    return
  fi
  local joined="" item
  for item in "${stack[@]}"; do
    joined="${joined}/${item}"
  done
  printf '%s' "$joined"
}

# True when an existing component of the path is a symlink.
#
# The walk does NOT collapse ".." first. lexical_path("$root/link/..") is
# $root, so the symlink is gone before it can be seen, and mkdir then
# follows the link and applies ".." against the target. A symlink is
# reported as soon as the walk lands on it, before a later ".." is applied.
# The walk stops at the first component that does not exist, so a missing
# tail cannot hide a symlink in the prefix. `-L` is tested before `-e`:
# `-d` follows the link and would answer about the target.
path_has_symlink() {
  local input="$1" rest part current="/"
  case "$input" in
    /*) ;;
    *) input="$PWD/$input" ;;
  esac
  rest="${input#/}"
  while [ -n "$rest" ]; do
    case "$rest" in
      */*)
        part="${rest%%/*}"
        rest="${rest#*/}"
        ;;
      *)
        part="$rest"
        rest=""
        ;;
    esac
    case "$part" in
      "" | .) continue ;;
      ..)
        # The component we would pop was already inspected when we landed
        # on it. Popping here must not skip a symlink we have not visited.
        current="$(dirname -- "$current")"
        [ -n "$current" ] || current="/"
        continue
        ;;
    esac
    if [ "$current" = "/" ]; then
      current="/$part"
    else
      current="$current/$part"
    fi
    if [ -L "$current" ]; then
      return 0
    fi
    if [ ! -e "$current" ]; then
      return 1
    fi
  done
  return 1
}

# The absolute, symlink-resolved form of a path, whether or not it exists.
#
# Existing components are resolved physically (cd+pwd -P, which follows a
# symlink) and ".." is applied to that physical path, so a link followed
# by ".." is the parent of the target — the path mkdir will actually
# create. ".." in a tail that does not exist yet is collapsed only after
# that, so /sandbox/missing/../../victim is still /victim. `readlink -f`
# is GNU-only. On macOS /tmp is a symlink to /private/tmp.
#
# One pass of the walk is not the fixed point: a missing tail is
# collapsed LEXICALLY, so a symlink that enters the path only through
# that collapse is left unexpanded — /etc is /private/etc on macOS, and
# a UNIT_DIR whose ".."s climb back to /etc/systemd/system then never
# matches the candidate that resolves the link. Feeding the result
# through the walk again resolves every component that now exists; the
# existing prefix only grows more physical with each pass, so the
# result settles after at most one extra pass. The cap turns an
# unforeseen cycle into a silent stop instead of a hang.
resolve_path() {
  local input="$1" prev="" resolved="" pass
  resolved="$input"
  for pass in 1 2 3 4; do
    prev="$resolved"
    resolved="$(resolve_path_once "$resolved")"
    [ "$resolved" = "$prev" ] && break
  done
  printf '%s' "$resolved"
}

resolve_path_once() {
  local input="$1" rest part head="/" next
  case "$input" in
    /*) ;;
    *) input="$PWD/$input" ;;
  esac
  rest="${input#/}"
  while [ -n "$rest" ]; do
    case "$rest" in
      */*)
        part="${rest%%/*}"
        rest="${rest#*/}"
        ;;
      *)
        part="$rest"
        rest=""
        ;;
    esac
    case "$part" in
      "" | .) continue ;;
      ..)
        if [ -d "$head" ] || [ -L "$head" ]; then
          head="$(cd -- "$head/.." 2>/dev/null && pwd -P)" || head="$(dirname -- "$head")"
          [ -n "$head" ] || head="/"
          continue
        fi
        # The head does not exist. The ".." and whatever follows are a
        # missing tail; collapse them against the head we have.
        if [ -n "$rest" ]; then
          lexical_path "${head%/}/../$rest"
        else
          lexical_path "${head%/}/.."
        fi
        return
        ;;
    esac
    if [ "$head" = "/" ]; then
      next="/$part"
    else
      next="$head/$part"
    fi
    if [ -e "$next" ] || [ -L "$next" ]; then
      if [ -d "$next" ] || [ -L "$next" ]; then
        head="$(cd -- "$next" 2>/dev/null && pwd -P)" || head="$next"
        continue
      fi
      # A file. Further components cannot be directories.
      if [ -n "$rest" ]; then
        lexical_path "$next/$rest"
      else
        printf '%s' "$next"
      fi
      return
    fi
    if [ -n "$rest" ]; then
      lexical_path "$next/$rest"
    else
      lexical_path "$next"
    fi
    return
  done
  printf '%s' "$head"
}

# True when $1 is $2 or lives under it. Both sides must already have been
# resolved with resolve_path.
path_under() {
  local path="$1" root="$2"
  case "$path" in
    "$root") return 0 ;;
    "$root"/*) return 0 ;;
  esac
  return 1
}

# The systemd unit directories. A unit file written into one of them is a
# LIVE unit: systemd reads it on the next daemon-reload and runs it.
#
# The list is HARD-CODED. It used to be an environment variable, and a
# non-sandbox run that set SYSTEMD_UNIT_DIRS to a sandbox path made
# is_systemd_unit_dir answer false for /etc/systemd/system. The guard
# then let the run rewrite the live unit. An environment variable must
# not be able to hide a directory systemd actually reads.
LIVE_SYSTEMD_UNIT_DIRS="/etc/systemd/system /run/systemd/system /usr/lib/systemd/system /lib/systemd/system"
# Sandbox tests add a directory to the live set so they can prove a
# refused run did not write a unit file. The addition never replaces
# the hard-coded list, and a non-sandbox run that sets it is refused
# below — the knob cannot retarget the live check.
SYSTEMD_UNIT_DIRS_OVERRIDDEN=0
if [ -n "${SYSTEMD_UNIT_DIRS+x}" ]; then SYSTEMD_UNIT_DIRS_OVERRIDDEN=1; fi
SYSTEMD_UNIT_DIRS="${SYSTEMD_UNIT_DIRS:-}"

# True when the directory is one systemd reads units from.
is_systemd_unit_dir() {
  local dir="$1" candidate extras=""
  dir="$(resolve_path "$dir")"
  # The extra directories are consulted only in a sandbox run. Outside
  # one they are refused before this function is asked, but a caller
  # that reaches here anyway must still not be able to hide a live dir.
  if [ "$SANDBOX" = "1" ]; then
    extras="$SYSTEMD_UNIT_DIRS"
  fi
  for candidate in $LIVE_SYSTEMD_UNIT_DIRS $extras; do
    [ -n "$candidate" ] || continue
    candidate="$(resolve_path "$candidate")"
    if [ "$dir" = "$candidate" ]; then
      return 0
    fi
    case "$dir" in
      "$candidate"/*) return 0 ;;
    esac
  done
  return 1
}

# True when the path is one the live fleet already uses.
#
# A sandbox run that canonicalizes onto one of these still writes the
# live unit, the live script, or a live runner home. The string prefix
# check does not see that when SANDBOX_ROOT itself was followed onto
# the live tree.
is_live_fleet_path() {
  local path="$1" home resolved
  resolved="$(resolve_path "$path")"
  if is_systemd_unit_dir "$resolved"; then
    return 0
  fi
  if [ "$resolved" = "$(resolve_path "$DEFAULT_INSTALL_PATH")" ]; then
    return 0
  fi
  for home in $DEFAULT_RUNNER_HOMES; do
    [ -n "$home" ] || continue
    home="$(resolve_path "$home")"
    if [ "$resolved" = "$home" ]; then
      return 0
    fi
    # A path under a live runner home is that home's tree. Equality
    # alone accepted .../actions-runner-linux/_work.
    case "$resolved" in
      "$home"/*) return 0 ;;
    esac
  done
  return 1
}

# Refuse a sandbox write that would leave the sandbox or touch the live fleet.
#
# Called before anything is written, and again after a mkdir: creating
# the missing component must not turn a path that escaped into one the
# check now accepts.
assert_sandbox_writes() {
  local target resolved
  local -a targets=("$INSTALL_PATH" "$UNIT_DIR")
  [ "$SANDBOX" = "1" ] || return 0
  if path_has_symlink "$SANDBOX_ROOT"; then
    log "ERROR: SANDBOX_ROOT is a symlink or contains one ($SANDBOX_ROOT)."
    log "ERROR: following it would make the containment root the live fleet."
    exit 1
  fi
  if [ "${#RUNNER_HOME_LIST[@]}" -gt 0 ]; then
    targets+=("${RUNNER_HOME_LIST[@]}")
  fi
  for target in "${targets[@]}"; do
    [ -n "$target" ] || continue
    if path_has_symlink "$target"; then
      log "ERROR: refusing a symlink in a sandbox path ($target)."
      log "ERROR: a symlink is followed by mkdir and would write outside the sandbox."
      exit 1
    fi
    resolved="$(resolve_path "$target")"
    if ! path_under "$resolved" "$SANDBOX_ROOT_RESOLVED"; then
      log "ERROR: SANDBOX=1, but $target resolves to $resolved,"
      log "ERROR: which is outside the sandbox root $SANDBOX_ROOT_RESOLVED."
      log "ERROR: refusing to touch anything outside the sandbox."
      exit 1
    fi
    if is_live_fleet_path "$resolved"; then
      log "ERROR: $target resolves to a live fleet path ($resolved)."
      log "ERROR: a sandbox run must not write the live unit, the live script, or a live runner home."
      exit 1
    fi
  done
}

# The runner homes as absolute, resolved paths, joined by a space.
#
# A relative runner home would make every path derived from it relative as
# well, and the routine's cache sweep would then delete paths relative to
# the unit's working directory (/).
resolved_runner_homes() {
  local -a homes=() out=()
  local home joined=""
  if [ -n "$1" ]; then
    read -r -a homes <<<"$1"
  fi
  if [ "${#homes[@]}" -gt 0 ]; then
    for home in "${homes[@]}"; do
      [ -n "$home" ] || continue
      out+=("$(resolve_path "$home")")
    done
  fi
  if [ "${#out[@]}" -gt 0 ]; then
    for home in "${out[@]}"; do
      [ -n "$home" ] || continue
      joined="$joined $home"
    done
  fi
  printf '%s' "${joined# }"
}

# Replace the runner home list with the resolved one.
normalize_runner_homes() {
  local joined
  joined="$(resolved_runner_homes "$RUNNER_HOMES")"
  RUNNER_HOME_LIST=()
  if [ -n "$joined" ]; then
    read -r -a RUNNER_HOME_LIST <<<"$joined"
  fi
}

if [ "$SANDBOX" = "1" ] && [ "$LIVE" = "1" ]; then
  log "ERROR: --live cannot be combined with SANDBOX=1."
  exit 1
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
fi

# A sandbox run writes only into the sandbox, which the invoking user owns,
# so it never needs sudo — and must never wait for a password prompt.
if [ "$SANDBOX" = "1" ]; then
  SUDO=""
fi

# A symlinked sandbox root is refused before it is resolved. pwd -P
# would follow it and then treat the target as the containment root,
# so every "inside the sandbox" write would land on the live fleet.
if [ "$SANDBOX" = "1" ] && path_has_symlink "$SANDBOX_ROOT"; then
  log "ERROR: SANDBOX_ROOT is a symlink or contains one ($SANDBOX_ROOT)."
  log "ERROR: following it would make the containment root the live fleet."
  exit 1
fi
SANDBOX_ROOT_RESOLVED="$(resolve_path "$SANDBOX_ROOT")"

if [ "$SANDBOX" = "1" ]; then
  # Everything the run writes into is forced into the sandbox unless the
  # operator names it explicitly.
  if [ "$RUNNER_HOMES_OVERRIDDEN" -eq 0 ]; then
    RUNNER_HOMES="$SANDBOX_ROOT/actions-runner-linux"
  fi
  if [ "$INSTALL_PATH_OVERRIDDEN" -eq 0 ]; then
    INSTALL_PATH="$SANDBOX_ROOT/bin/runner-disk-cleanup.sh"
  fi
  if [ "$UNIT_DIR_OVERRIDDEN" -eq 0 ]; then
    UNIT_DIR="$SANDBOX_ROOT/systemd"
  fi
  SERVICE_UNIT="$UNIT_DIR/runner-disk-cleanup.service"
  TIMER_UNIT="$UNIT_DIR/runner-disk-cleanup.timer"
  RUNNER_HOME_LIST=()
  if [ -n "$RUNNER_HOMES" ]; then
    read -r -a RUNNER_HOME_LIST <<<"$RUNNER_HOMES"
  fi
  # Check the paths as named, before they are rewritten to their physical
  # form. A symlink is invisible once resolve_path has followed it.
  assert_sandbox_writes
  normalize_runner_homes
  log "sandbox mode: everything stays under $SANDBOX_ROOT_RESOLVED"
else
  # SYSTEMD_UNIT_DIRS used to BE the live-directory list. A non-sandbox
  # run that set it to a sandbox path made /etc/systemd/system look
  # non-live, and the run rewrote the live unit. The hard-coded list
  # above is what the guard trusts; setting the variable is refused
  # rather than silently ignored, so the operator sees why.
  if [ "$SYSTEMD_UNIT_DIRS_OVERRIDDEN" = "1" ]; then
    log "ERROR: SYSTEMD_UNIT_DIRS cannot retarget the live unit directories."
    log "ERROR: a non-sandbox run that sets it would hide /etc/systemd/system"
    log "ERROR: and rewrite the LIVE runner-disk-cleanup.service."
    log "ERROR: unset SYSTEMD_UNIT_DIRS, or run with SANDBOX=1."
    exit 1
  fi

  # The runner homes are compared RESOLVED: a home that is spelled through
  # a symlink (/home/<user>.linux -> <user>.guest) IS the live home, and a
  # run that names it has to be treated as one.
  runner_homes_resolved="$(resolved_runner_homes "$RUNNER_HOMES")"
  default_runner_homes_resolved="$(resolved_runner_homes "$DEFAULT_RUNNER_HOMES")"
  install_path_resolved="$(resolve_path "$INSTALL_PATH")"
  default_install_path_resolved="$(resolve_path "$DEFAULT_INSTALL_PATH")"

  if [ "$LIVE" = "1" ]; then
    if [ "$install_path_resolved" != "$default_install_path_resolved" ] ||
      ! is_systemd_unit_dir "$UNIT_DIR"; then
      log "ERROR: --live requires the live INSTALL_PATH ($DEFAULT_INSTALL_PATH) and a live systemd UNIT_DIR."
      log "ERROR: got INSTALL_PATH=$INSTALL_PATH and UNIT_DIR=$UNIT_DIR."
      exit 1
    fi
  fi

  # A run that changes the install directory but not the runner homes
  # would write that directory into the LIVE runners' .path file, which is
  # the pollution that put a dead PATH entry into every job on the fleet.
  install_bin_dir="$(resolve_path "$(dirname -- "$INSTALL_PATH")")"
  default_bin_dir="$(resolve_path "$(dirname -- "$DEFAULT_INSTALL_PATH")")"
  if [ "$runner_homes_resolved" = "$default_runner_homes_resolved" ] &&
    [ "$install_bin_dir" != "$default_bin_dir" ]; then
    log "ERROR: INSTALL_PATH was overridden to $INSTALL_PATH but RUNNER_HOMES was not."
    log "ERROR: the default RUNNER_HOMES point at the LIVE runners, so this run"
    log "ERROR: would write $install_bin_dir into their .path file."
    log "ERROR: set RUNNER_HOMES explicitly, or run with SANDBOX=1."
    exit 1
  fi

  # The mirror image of the rule above, and the one that used to be
  # missing: a run that changes the install path but leaves the unit
  # directory at the LIVE one rewrites
  # /etc/systemd/system/runner-disk-cleanup.service to execute the new
  # path. The live timer runs that unit every 15 minutes, so a path that
  # does not exist — or that the sweep removes — makes the disk cleanup
  # die silently on every tick, the root filesystem fills, and both Linux
  # runners go offline with zero-step jobs.
  if is_systemd_unit_dir "$UNIT_DIR" &&
    [ "$install_path_resolved" != "$default_install_path_resolved" ]; then
    log "ERROR: UNIT_DIR is a live systemd unit directory ($UNIT_DIR) and INSTALL_PATH is not the default ($INSTALL_PATH)."
    log "ERROR: this run would rewrite the LIVE runner-disk-cleanup.service to"
    log "ERROR: execute $INSTALL_PATH, and the live timer would then fail on every tick."
    log "ERROR: set UNIT_DIR to a directory systemd does not read, or run with SANDBOX=1."
    exit 1
  fi

  # And the other way round: units that systemd does not read, but that
  # point at the LIVE install path, would enable the LIVE timer while the
  # operator believes the run is isolated.
  if ! is_systemd_unit_dir "$UNIT_DIR" &&
    [ "$install_path_resolved" = "$default_install_path_resolved" ]; then
    log "ERROR: UNIT_DIR is not a systemd unit directory ($UNIT_DIR) but INSTALL_PATH is the live default ($INSTALL_PATH)."
    log "ERROR: enabling the timer would enable the LIVE runner-disk-cleanup.timer."
    log "ERROR: set INSTALL_PATH to a non-default path, or use the live defaults for both."
    exit 1
  fi

  # Backstop for a mix the guards above do not name. Customizing host
  # configuration (RUNNER_HOMES, HOME_DIR or DATA_MOUNT) while leaving
  # INSTALL_PATH and UNIT_DIR at their live defaults overwrites the live
  # routine, rewrites the live unit and starts the live timer — so it
  # requires an explicit --live opt-in (whereas an isolated verification
  # sets INSTALL_PATH and UNIT_DIR, or SANDBOX=1).
  if is_systemd_unit_dir "$UNIT_DIR" &&
    [ "$install_path_resolved" = "$default_install_path_resolved" ]; then
    if [ "$LIVE" != "1" ] && {
      [ "$runner_homes_resolved" != "$default_runner_homes_resolved" ] ||
        [ "$HOME_DIR_OVERRIDDEN" = "1" ] ||
        [ "$DATA_MOUNT_OVERRIDDEN" = "1" ]
    }; then
      log "ERROR: a non-sandbox run must be entirely LIVE or entirely ISOLATED."
      log "ERROR: INSTALL_PATH and UNIT_DIR point at the live host while host configuration (RUNNER_HOMES, HOME_DIR or DATA_MOUNT) was customized without --live."
      log "ERROR: pass --live to install this host configuration onto the live host, or set INSTALL_PATH and UNIT_DIR (or SANDBOX=1) for an isolated run."
      exit 1
    fi
  elif [ "$runner_homes_resolved" = "$default_runner_homes_resolved" ]; then
    log "ERROR: a non-sandbox run must be entirely LIVE or entirely ISOLATED."
    log "ERROR: INSTALL_PATH and UNIT_DIR are isolated while RUNNER_HOMES still points at the live default."
    log "ERROR: set RUNNER_HOMES explicitly, or run with SANDBOX=1."
    exit 1
  fi

  normalize_runner_homes
fi

uname_s="$(uname -s)"

# The user that owns a directory. GNU stat and BSD stat spell this
# differently, and the installer runs on both (systemd on Linux, launchd on
# macOS), so both are tried. Never hardcoded: the runner service runs as
# the owner of its runner home.
dir_owner() {
  local dir="$1" owner numeric
  owner="$(stat -c '%U' "$dir" 2>/dev/null || true)"
  if [ -z "$owner" ]; then
    owner="$(stat -f '%Su' "$dir" 2>/dev/null || true)"
  fi
  # An id with no passwd entry comes back as UNKNOWN; fall back to the
  # numeric id, which chown and sudo both accept.
  if [ -z "$owner" ] || [ "$owner" = "UNKNOWN" ]; then
    numeric="$(stat -c '%u' "$dir" 2>/dev/null || true)"
    if [ -z "$numeric" ]; then
      numeric="$(stat -f '%u' "$dir" 2>/dev/null || true)"
    fi
    [ -n "$numeric" ] && owner="$numeric"
  fi
  printf '%s' "$owner"
}

# The group that owns a directory, same GNU/BSD split as dir_owner.
dir_group() {
  local dir="$1" group numeric
  group="$(stat -c '%G' "$dir" 2>/dev/null || true)"
  if [ -z "$group" ]; then
    group="$(stat -f '%Sg' "$dir" 2>/dev/null || true)"
  fi
  if [ -z "$group" ] || [ "$group" = "UNKNOWN" ]; then
    numeric="$(stat -c '%g' "$dir" 2>/dev/null || true)"
    if [ -z "$numeric" ]; then
      numeric="$(stat -f '%g' "$dir" 2>/dev/null || true)"
    fi
    [ -n "$numeric" ] && group="$numeric"
  fi
  printf '%s' "$group"
}

# A string as a single-quoted shell argument.
quote_for_shell() {
  local q="'" e="'\\''"
  printf "'%s'" "${1//$q/$e}"
}

# The home directory of a user, when it can be read.
#
# getent is not on macOS, and a user whose entry cannot be read is not a
# failure here: the installer's commands use absolute paths, so HOME is
# then left out of the command's environment instead of being root's.
target_home() {
  local user="$1" entry=""
  local -a fields
  case "$user" in
    "" | - | +) return 1 ;;
  esac
  if command -v getent >/dev/null 2>&1; then
    entry="$(getent passwd -- "$user" 2>/dev/null)" || entry=""
    entry="${entry%%$'\n'*}"
    if [ -n "$entry" ] && [ "${entry%%:*}" = "$user" ]; then
      IFS=: read -r -a fields <<<"$entry"
      if [ "${#fields[@]}" -ge 6 ] && [ -n "${fields[5]:-}" ]; then
        printf '%s' "${fields[5]}"
        return 0
      fi
      return 1
    fi
  fi
  # A user name is a passwd entry, not a shell fragment: only the
  # characters a passwd name can hold are accepted before eval.
  # Reject leading "-"/"+" and purely numeric strings so bash never
  # treats ~<num> or ~-<num> as a DIRSTACK expansion to $PWD.
  case "$user" in
    "" | -* | +* | *[!A-Za-z0-9._-]*) return 1 ;;
  esac
  case "$user" in
    *[!0-9]*) ;;
    *) return 1 ;;
  esac
  # The shell expands ~user through the same database. The name is
  # restricted above, so the expansion is never a shell fragment, and an
  # unknown user leaves the tilde unexpanded — which is how the failure
  # is detected.
  entry="$(eval "printf '%s' ~${user}" 2>/dev/null || true)"
  case "$entry" in
    "" | "~" | "~"*) return 1 ;;
  esac
  printf '%s' "$entry"
}

# Run a command as another user.
#
# Root does not need an escalation command to reach another account:
# setpriv, runuser and su all drop privileges. They are tried in that
# order, and sudo comes LAST — a root host does not always have sudo
# installed (a minimal container image has none), and requiring it fails
# a perfectly good host over a missing helper.
#
# The installer needs the switch for exactly one reason: the runner's
# work tree has to be created, and VERIFIED, as the user the runner
# service runs as. That user is often not the invoking one — a
# root-owned runner home is exactly the case the installer repairs — so
# a host that could not switch could not verify anything, and the
# install aborted on a perfectly healthy runner.
#
# The command runs under `env -i` with an allowlist, so it sees the same
# environment whichever helper was used: PATH, USER, LOGNAME and the
# target's HOME. sudo's env_reset does that too, but setpriv keeps the
# WHOLE invoking environment (HOME=/root included) and runuser/su fix
# only HOME and SHELL — so the same command would act on a different
# identity depending on which helper the host happened to have.
#
# The command starts in a directory the target can reach: its home, else
# /. setpriv keeps the invoker's working directory (/root, typically),
# and an unset HOME does NOT make programs fall back to passwd — Go's
# os.UserHomeDir() reads $HOME and nothing else.
#
# A failed SWITCH is reported as 2 and not as the status of the command:
# the command never ran, so its status says nothing about what happened,
# and the caller has to be able to tell the two apart. The probe that
# tells them apart runs `env` and not `true`: `true` is a shell builtin,
# and a switch helper EXECS the command it was given.
as_user() {
  local user="$1"
  shift
  local invoking status=0 home="" dir="/" gid arg quoted
  local -a clean=(env -i "PATH=${PATH:-/usr/bin:/bin}" "USER=$user" "LOGNAME=$user")
  local -a run priv

  invoking="$(id -un)"
  if [ "$invoking" = "$user" ]; then
    status=0
    "$@" || status=$?
    return "$status"
  fi

  if home="$(target_home "$user")"; then
    clean+=("HOME=$home")
    case "$home" in
      /*) dir="$home" ;;
    esac
  fi
  # shellcheck disable=SC2016
  run=("${clean[@]}" /bin/sh -c 'cd "$1" 2>/dev/null || cd /; shift; exec "$@"' sh "$dir" "$@")

  if [ "$(id -u)" -eq 0 ]; then
    if command -v setpriv >/dev/null 2>&1; then
      if ! gid="$(id -g "$user" 2>/dev/null)"; then
        gid=""
      fi
      case "$gid" in
        "" | *[!0-9]*)
          log_stderr "WARN: could not resolve numeric gid for $user; skipping setpriv"
          ;;
        *)
          priv=(--reuid="$user" --regid="$gid" --init-groups --)
          status=0
          setpriv "${priv[@]}" "${run[@]}" || status=$?
          if [ "$status" = "0" ]; then
            return 0
          fi
          if setpriv "${priv[@]}" env >/dev/null 2>&1; then
            return "$status"
          fi
          log_stderr "WARN: setpriv could not switch to $user; trying the next helper"
          ;;
      esac
    fi
    if command -v runuser >/dev/null 2>&1; then
      status=0
      runuser -u "$user" -- "${run[@]}" || status=$?
      if [ "$status" = "0" ]; then
        return 0
      fi
      if runuser -u "$user" -- env >/dev/null 2>&1; then
        return "$status"
      fi
      log_stderr "WARN: runuser could not switch to $user; trying the next helper"
    fi
    if command -v su >/dev/null 2>&1; then
      # su takes the command as ONE string, so the arguments are quoted
      # into it.
      quoted=""
      for arg in "${run[@]}"; do
        quoted="$quoted $(quote_for_shell "$arg")"
      done
      status=0
      su -s /bin/sh -c "exec$quoted" "$user" || status=$?
      if [ "$status" = "0" ]; then
        return 0
      fi
      if su -s /bin/sh -c "exec env" "$user" >/dev/null 2>&1; then
        return "$status"
      fi
      log_stderr "WARN: su could not switch to $user; trying the next helper"
    fi
  fi

  # sudo is the last helper: it is the one that can ask for a password,
  # and a host with none of the others may still have it. Both root and
  # non-root callers use the non-interactive form so a misconfigured PAM
  # or sudoers entry fails instead of hanging on a prompt.
  if command -v sudo >/dev/null 2>&1; then
    status=0
    sudo -n -u "$user" -- "${run[@]}" || status=$?
    if [ "$status" = "0" ]; then
      return 0
    fi
    if sudo -n -u "$user" -- env >/dev/null 2>&1; then
      return "$status"
    fi
    log_stderr "ERROR: could not switch to $user"
    return 2
  fi

  log_stderr "ERROR: cannot run a command as $user"
  log_stderr "ERROR: this host has no setpriv, runuser, su or sudo that can switch users"
  return 2
}

# The user the runner service actually runs as, taken from its systemd unit.
#
# The unit is the only place the real user is written down. The owner of the
# runner home is just a proxy for it, and that proxy is wrong exactly in the
# case this install exists to repair: a root-owned runner home.
runner_service_user() {
  local runner_dir="${1:-}" dir unit user work
  [ -n "$runner_dir" ] || return 1
  # The unit directory this run writes to is NOT the only place the
  # runner's unit can be: systemd reads several directories, and a run
  # with an isolated unit directory still has to find the unit that names
  # the user the runner runs as. Without this, a root-owned runner home
  # could not be repaired by a run whose units go somewhere else - and
  # the run refused, because the unit is the only place the real user is
  # written down.
  local -a search_dirs=("$UNIT_DIR") extra_dirs=()
  if [ "${SANDBOX:-0}" = "1" ]; then
    if [ -n "${SYSTEMD_UNIT_DIRS:-}" ]; then
      read -r -a extra_dirs <<<"${SYSTEMD_UNIT_DIRS:-}"
    fi
  else
    read -r -a extra_dirs <<<"$LIVE_SYSTEMD_UNIT_DIRS"
  fi
  if [ "${#extra_dirs[@]}" -gt 0 ]; then
    search_dirs+=("${extra_dirs[@]}")
  fi
  for dir in "${search_dirs[@]}"; do
    [ -n "$dir" ] || continue
    for unit in "$dir"/actions.runner.*.service; do
      [ -f "$unit" ] || continue
      user="$(sed -n 's/^User[[:space:]]*=[[:space:]]*//p' "$unit" 2>/dev/null | head -n 1)"
      [ -n "$user" ] || continue
      # A unit can name a user that does not exist on this host; that is not a
      # user to chown anything to.
      id "$user" >/dev/null 2>&1 || continue
      # The first unit on the host is not this runner's unit. Two runners
      # owned by different users would otherwise hand the first user's
      # identity to every root-owned home.
      work="$(sed -n 's/^WorkingDirectory[[:space:]]*=[[:space:]]*//p' "$unit" 2>/dev/null | head -n 1)"
      [ -n "$work" ] || continue
      [ "$(resolve_path "$work")" = "$(resolve_path "$runner_dir")" ] || continue
      printf '%s' "$user"
      return 0
    done
  done
  return 1
}

# The user that must own the runner home, and the group to chown it with.
# Prints "<owner> <group>"; returns 1 when it cannot be determined.
#
# Normally that user is the owner of the runner home. A ROOT-owned runner
# home is the failure state this install repairs, and the owner of the
# directory cannot be the answer in that case: the recursive chown becomes a
# no-op and the write check trivially passes, so the install reports success
# while the non-root runner service still cannot write its work directory.
# The runner service's own unit names the real user, so it is asked instead.
runner_owner_and_group() {
  local runner_dir="$1" owner group svc_owner
  owner="$(dir_owner "$runner_dir")"
  if [ -z "$owner" ]; then
    log_stderr "WARN: cannot determine the owner of $runner_dir"
    return 1
  fi
  # Read the group before the chown — the chown changes it.
  group="$(dir_group "$runner_dir")"
  case "$owner" in
    root | 0)
      svc_owner="$(runner_service_user "$runner_dir" || true)"
      if [ -z "$svc_owner" ]; then
        log_stderr "WARN: $runner_dir is root-owned and no runner service unit names a user"
        return 1
      fi
      log_stderr "$runner_dir is root-owned; the runner service runs as $svc_owner"
      owner="$svc_owner"
      group="$owner"
      ;;
  esac
  if [ -z "$group" ]; then
    group="$(id -gn "$owner" 2>/dev/null || printf '%s' "$owner")"
  fi
  printf '%s %s' "$owner" "$group"
}

install_script() {
  if [ ! -f "$SOURCE_SCRIPT" ]; then
    log "ERROR: $SOURCE_SCRIPT not found (run this from the repository checkout)"
    exit 1
  fi

  if [ -f "$INSTALL_PATH" ]; then
    if cmp -s "$SOURCE_SCRIPT" "$INSTALL_PATH"; then
      log "$INSTALL_PATH already matches the repo copy"
    else
      # The host copy is the one proven under real disk pressure, and it is
      # NOT the same file as the repo copy: the repo copy parameterises the
      # host-specific paths and adds the liveness and dry-run guards. So
      # replacing it is a decision the operator has to make, and the old copy
      # is kept next to the new one so it can be put back.
      if [ "$FORCE" != "1" ]; then
        log "ERROR: $INSTALL_PATH differs from $SOURCE_SCRIPT."
        log "ERROR: the host copy is the one proven under real disk pressure."
        log "ERROR: back it up and re-run with --force to overwrite it:"
        log "ERROR:   $0 --force"
        exit 1
      fi
      if $SUDO cp -p -- "$INSTALL_PATH" "$INSTALL_PATH.bak" 2>/dev/null; then
        log "backed up the previous $INSTALL_PATH to $INSTALL_PATH.bak"
      else
        log "ERROR: could not back up $INSTALL_PATH to $INSTALL_PATH.bak; refusing to overwrite it"
        exit 1
      fi
    fi
  fi

  $SUDO install -m 0755 "$SOURCE_SCRIPT" "$INSTALL_PATH"
  log "installed $INSTALL_PATH"
}

# Refuse a unit value containing characters that would split quoting, expand
# systemd specifiers, or inject additional directives into the unit file.
reject_unit_unsafe_value() {
  local knob_name="$1" knob_value="$2" bs="\\"
  case "$knob_value" in
    *'"'* | *"'"* | *"$bs"* | *'%'* | *'$'* | *'`'* | *$'\n'* | *$'\r'*)
      log "ERROR: $knob_name contains a character that would break the systemd unit ($knob_value)"
      log "ERROR: a quote, backslash, percent, dollar, backtick or newline would split or inject the unit."
      exit 1
      ;;
  esac
}

install_units() {
  reject_unit_unsafe_value "INSTALL_PATH" "$INSTALL_PATH"
  reject_unit_unsafe_value "RUNNER_HOMES" "$RUNNER_HOMES"

  local -a env_lines=("Environment=HOME=/root")
  local persisted_runner_homes default_resolved persisted_home_dir persisted_data_mount
  persisted_runner_homes="$(resolved_runner_homes "$RUNNER_HOMES")"
  default_resolved="$(resolved_runner_homes "$DEFAULT_RUNNER_HOMES")"
  if [ "$RUNNER_HOMES_OVERRIDDEN" = "1" ] || [ "$SANDBOX" = "1" ] ||
    [ "$persisted_runner_homes" != "$default_resolved" ]; then
    reject_unit_unsafe_value "RUNNER_HOMES" "$persisted_runner_homes"
    env_lines+=("Environment=\"RUNNER_HOMES=${persisted_runner_homes}\"")
  fi

  if [ "$HOME_DIR_OVERRIDDEN" = "1" ] || [ -n "$HOME_DIR" ]; then
    case "$HOME_DIR" in
      *[![:space:]]*) ;;
      *)
        log "ERROR: HOME_DIR must not be empty when explicitly set."
        exit 1
        ;;
    esac
    reject_unit_unsafe_value "HOME_DIR" "$HOME_DIR"
    persisted_home_dir="$(resolve_path "$HOME_DIR")"
    reject_unit_unsafe_value "HOME_DIR" "$persisted_home_dir"
    env_lines+=("Environment=\"HOME_DIR=${persisted_home_dir}\"")
  fi

  if [ "$DATA_MOUNT_OVERRIDDEN" = "1" ] || [ -n "$DATA_MOUNT" ]; then
    reject_unit_unsafe_value "DATA_MOUNT" "$DATA_MOUNT"
    case "$DATA_MOUNT" in
      *[![:space:]]*)
        persisted_data_mount="$(resolve_path "$DATA_MOUNT")"
        reject_unit_unsafe_value "DATA_MOUNT" "$persisted_data_mount"
        ;;
      *)
        persisted_data_mount=""
        ;;
    esac
    env_lines+=("Environment=\"DATA_MOUNT=${persisted_data_mount}\"")
  fi

  # The unit files are written to a temporary file in the SAME directory
  # and renamed into place. `tee` truncates the live unit in place, and a
  # `systemctl daemon-reload` that races the write loads a half-written
  # unit; a rename(2) within the directory is atomic, so systemd only
  # ever sees the complete unit.
  local service_tmp timer_tmp
  service_tmp="$UNIT_DIR/.runner-disk-cleanup.service.$$"
  timer_tmp="$UNIT_DIR/.runner-disk-cleanup.timer.$$"

  {
    printf '%s\n' \
      "[Unit]" \
      "Description=Reclaim disk space used by the self-hosted GitHub Actions runners" \
      "After=local-fs.target" \
      "" \
      "[Service]" \
      "Type=oneshot" \
      "ExecStart=\"${INSTALL_PATH}\"" \
      "${env_lines[@]}" \
      "Nice=19" \
      "IOSchedulingClass=idle" \
      "# The sweep must never wedge the timer slot; a hung prune is worse than a" \
      "# skipped one, because the next pass would also queue behind it." \
      "TimeoutStartSec=600"
  } | $SUDO tee "$service_tmp" >/dev/null
  $SUDO chmod 0644 "$service_tmp"
  $SUDO mv -f -- "$service_tmp" "$SERVICE_UNIT"

  $SUDO tee "$timer_tmp" >/dev/null <<'UNIT'
[Unit]
Description=Run the runner disk cleanup every 15 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=15min
AccuracySec=1min
Unit=runner-disk-cleanup.service

[Install]
WantedBy=timers.target
UNIT
  $SUDO chmod 0644 "$timer_tmp"
  $SUDO mv -f -- "$timer_tmp" "$TIMER_UNIT"

  log "installed $SERVICE_UNIT"
  log "installed $TIMER_UNIT"
}

# Hand the runner home back to the user that owns it.
#
# The runner service runs as a non-root user and writes into _work, _diag
# and the checkout directories below them. When a root-run install creates
# or copies any of those, they end up root-owned and every job fails with
# "Access to the path ... is denied" while the runner looks healthy. So the
# whole runner home — including the work tree, which on the Colima VM is a
# bind-mount of the data disk — is chowned recursively to the runner user,
# and every file is made writable by its owner.
fix_runner_ownership() {
  local runner_dir owner group cred owner_group
  [ "${#RUNNER_HOME_LIST[@]}" -gt 0 ] || return 0
  for runner_dir in "${RUNNER_HOME_LIST[@]}"; do
    [ -n "$runner_dir" ] || continue
    if [ ! -d "$runner_dir" ]; then
      log "WARN: runner home $runner_dir does not exist; skipping it"
      continue
    fi
    # A sandbox run must not change the ownership of anything outside its
    # root: the live runners' tree is not a verification target, and a
    # recursive chown there is a fleet-wide mutation.
    if [ "$SANDBOX" = "1" ] && ! path_under "$(resolve_path "$runner_dir")" "$SANDBOX_ROOT_RESOLVED"; then
      log "WARN: $runner_dir is outside the sandbox root $SANDBOX_ROOT_RESOLVED; leaving its ownership untouched"
      continue
    fi

    if ! owner_group="$(runner_owner_and_group "$runner_dir")"; then
      log "ERROR: the user that must own $runner_dir could not be determined"
      log "ERROR: a root-owned runner home with no runner service unit is refused"
      log "ERROR: the install will not guess, and it will not report success"
      exit 1
    fi
    owner="${owner_group%% *}"
    group="${owner_group##* }"

    # The whole tree, recursively: a root-owned subdirectory is exactly what
    # breaks the job, and it hides behind a healthy-looking runner.
    if ! $SUDO chown -R "$owner:$group" "$runner_dir"; then
      log "ERROR: could not hand $runner_dir to $owner:$group"
      log "ERROR: the runner service would fail every job with a permission error"
      exit 1
    fi
    # u+rwX: read/write for the owner, and the execute bit on directories
    # (and on files that already had it) so the runner can traverse them.
    $SUDO chmod -R u+rwX "$runner_dir"

    # The credential files must not be group- or world-writable. "u+rwX"
    # never removes group/other write, so it leaves a 0664 .credentials
    # exactly as it found it — and any other non-root user on the host can
    # then read (and rewrite) the runner's credentials.
    #
    # A failure here fails the install: the alternative is a report of
    # success with credentials that every local user can read, which is
    # the exact defect the tightening exists to remove.
    for cred in "$runner_dir/.credentials" "$runner_dir/.credentials_rsaparams"; do
      if [ -L "$cred" ]; then
        log "ERROR: refusing symlinked credential file $cred"
        exit 1
      fi
      [ -f "$cred" ] || continue
      if ! $SUDO chmod 0600 "$cred"; then
        log "ERROR: could not restrict the permissions of $cred"
        log "ERROR: the runner's credentials would stay readable by other users on this host"
        exit 1
      fi
    done

    # These are created by the runner itself, but it must be able to: create
    # them AS the runner user so they are owned correctly from the start
    # instead of being root-owned leftovers.
    #
    # A failure is reported, not swallowed: a root-owned _tool, _temp or
    # _actions produces exactly the "assigned, zero steps" failure this
    # install repairs, and a silent mkdir hides it. The write check below
    # is what fails the install.
    if ! as_user "$owner" mkdir -p "$runner_dir/_work/_tool" \
                                        "$runner_dir/_work/_temp" \
                                        "$runner_dir/_work/_actions"; then
      log "WARN: could not create $runner_dir/_work/_tool, $runner_dir/_work/_temp and $runner_dir/_work/_actions"
      log "WARN: a root-owned work tree makes every job fail with a permission error"
    fi

    log "runner home $runner_dir owned by $owner:$group"
  done
}

# Assert that the runner user can really write into the work directory.
# This is the check that catches the root-owned-work-tree failure: the
# runner is assigned, the job dies in three seconds with zero steps, and
# nothing in the runner's own health check reports a problem.
verify_runner_writable() {
  local runner_dir owner rc=0 status=0 owner_group
  [ "${#RUNNER_HOME_LIST[@]}" -gt 0 ] || return 0
  for runner_dir in "${RUNNER_HOME_LIST[@]}"; do
    [ -n "$runner_dir" ] || continue
    if [ ! -d "$runner_dir" ]; then
      log "WARN: runner home $runner_dir does not exist; skipping the write check"
      continue
    fi

    if [ "$SANDBOX" = "1" ]; then
      assert_sandbox_writes
    fi
    if ! owner_group="$(runner_owner_and_group "$runner_dir")"; then
      log "ERROR: the user that must own $runner_dir could not be determined"
      log "ERROR: a root-owned runner home with no runner service unit is refused"
      log "ERROR: the install will not guess, and it will not report success"
      exit 1
    fi
    owner="${owner_group%% *}"

    # The check runs in a separate shell as the runner user; the single
    # quotes are deliberate, $1 is expanded by that shell at runtime.
    #
    # EVERY directory the runner writes into is probed, not just _work: a
    # root-owned _actions (where the actions are unpacked) or _diag (where
    # the worker logs go) produces exactly the same "assigned, zero steps"
    # failure as a root-owned _work, and a check that only looks at _work
    # reports success while the runner is still broken.
    status=0
    # shellcheck disable=SC2016
    as_user "$owner" sh -c '
        set -e
        home="$1"
        for target in "$home" "$home/_work" "$home/_work/_tool" "$home/_work/_temp" "$home/_work/_actions" "$home/_diag"; do
          mkdir -p "$target"
          probe="$target/.wtest"
          touch "$probe"
          rm -f "$probe"
        done
      ' sh "$runner_dir" || status=$?
    if [ "$status" = "0" ]; then
      log "verified: $owner can write $runner_dir and its work tree"
    elif [ "$status" = "2" ]; then
      log "ERROR: could not switch to $owner so write permissions on $runner_dir could not be verified"
      rc=2
    else
      log "ERROR: $owner cannot write $runner_dir or its work tree"
      log "ERROR: the runner service would fail every job with a permission error"
      if [ "$rc" = "0" ]; then
        rc=1
      fi
    fi
  done
  return "$rc"
}

assert_systemd_unit_path() {
  local unit_file="$1" unit_name expected actual
  unit_name="$(basename "$unit_file")"
  expected="$(resolve_path "$unit_file")"
  if ! actual="$($SUDO systemctl show -p FragmentPath -- "$unit_name" 2>/dev/null)"; then
    log "ERROR: could not query systemd FragmentPath for $unit_name"
    exit 1
  fi
  actual="${actual%%$'\n'*}"
  actual="${actual#FragmentPath=}"
  if [ -z "$actual" ]; then
    log "ERROR: systemd did not resolve a FragmentPath for $unit_name (expected $expected)"
    exit 1
  fi
  case "$actual" in
    /*) ;;
    *)
      log "ERROR: systemd returned a non-absolute FragmentPath for $unit_name ('$actual')"
      exit 1
      ;;
  esac
  if [ "$(resolve_path "$actual")" != "$expected" ]; then
    log "ERROR: systemd resolved $unit_name to $actual instead of $expected"
    log "ERROR: a higher-priority unit directory is shadowing $UNIT_DIR; refusing to touch the shadowed unit"
    exit 1
  fi
}

enable_timer() {
  # A unit that systemd does not read cannot be enabled — and
  # `systemctl enable runner-disk-cleanup.timer` resolves the unit name,
  # so an isolated run must skip systemctl instead of enabling the live
  # timer.
  if ! is_systemd_unit_dir "$UNIT_DIR"; then
    log "the unit directory $UNIT_DIR is not a systemd unit directory;"
    log "the timer was not enabled (enabling it would enable the LIVE timer)"
    return 0
  fi
  local timer_unit_name
  timer_unit_name="$(basename "$TIMER_UNIT")"
  $SUDO systemctl daemon-reload
  # Verify FragmentPath matches TIMER_UNIT before enabling --now by basename:
  # systemd 255 treats leading-slash unit arguments to runtime commands such
  # as `systemctl start` as filesystem mount paths (.mount), while bare unit
  # names follow systemd's search path (/etc/systemd/system before /run).
  assert_systemd_unit_path "$TIMER_UNIT"
  $SUDO systemctl enable --now "$timer_unit_name"
  log "enabled $timer_unit_name (every 15 minutes)"
}

run_once() {
  # An isolated run whose units live outside systemd verifies the installed
  # routine directly instead of calling `systemctl start`.
  if ! is_systemd_unit_dir "$UNIT_DIR"; then
    log "the unit directory $UNIT_DIR is not a systemd unit directory;"
    log "verifying the installed routine directly instead of through systemd"
    local -a verify_env=("RUNNER_HOMES=$(resolved_runner_homes "$RUNNER_HOMES")")
    if [ "$HOME_DIR_OVERRIDDEN" = "1" ] || [ -n "$HOME_DIR" ]; then
      verify_env+=("HOME_DIR=$(resolve_path "$HOME_DIR")")
    fi
    if [ "$DATA_MOUNT_OVERRIDDEN" = "1" ] || [ -n "$DATA_MOUNT" ]; then
      case "$DATA_MOUNT" in
        *[![:space:]]*) verify_env+=("DATA_MOUNT=$(resolve_path "$DATA_MOUNT")") ;;
        *) verify_env+=("DATA_MOUNT=") ;;
      esac
    fi
    if env "${verify_env[@]}" "$INSTALL_PATH" --status >/dev/null 2>&1; then
      log "the installed routine at $INSTALL_PATH ran (--status)"
    else
      log "ERROR: the installed routine at $INSTALL_PATH failed to run"
      exit 1
    fi
    return 0
  fi
  local service_unit_name
  service_unit_name="$(basename "$SERVICE_UNIT")"
  assert_systemd_unit_path "$SERVICE_UNIT"
  if $SUDO systemctl start "$service_unit_name"; then
    log "ran the cleanup routine once"
  else
    log "ERROR: the cleanup routine failed; inspect it with:"
    log "  sudo journalctl -u $service_unit_name -n 50"
    exit 1
  fi
}

# True when the .path file already lists the directory.
#
# The runner's runsvc.sh does `export PATH=$(cat .path)`. A newline is not
# a separator, so this installer writes one colon-joined line. The
# membership test still accepts a fragment on its own line, because older
# files have that shape, and a colon-joined line, so a re-run does not
# prepend the directory again.
path_file_has() {
  local path_file="$1" bin_dir="$2"
  grep -Fxq -- "$bin_dir" "$path_file" 2>/dev/null && return 0
  # The fragment is compared as a FIXED string. The old `case` pattern only
  # matched literally because the expansion happened to sit inside double
  # quotes — an expansion that lost its quotes would turn the fragment
  # into a glob, and a directory whose name contains ".", "*" or "[" would
  # then match far more than it should: a home directory called
  # "runner[1]" would look like it was already in the file, and the entry
  # would never be added and the runner would lose the tool.
  # The stream is wrapped in colons so that a fragment at either end of
  # the file is still delimited: the first fragment of the file has no
  # colon in front of it.
  printf '%s' ":$(tr '\n' ':' <"$path_file" 2>/dev/null):" |
    grep -Fq -- ":${bin_dir}:" && return 0
  return 1
}

# True when a mktemp path is a direct `.path.*` child of the runner home.
is_safe_path_tmp() {
  local runner_dir="$1" tmp_file="$2"
  case "$tmp_file" in
    "$runner_dir/.path."*)
      case "${tmp_file#"$runner_dir/.path."}" in
        "" | */*) return 1 ;;
        *) return 0 ;;
      esac
      ;;
    *) return 1 ;;
  esac
}

# Remove a validated, non-symlink `.path.*` temporary file as the runner user.
cleanup_path_tmp() {
  local owner="$1" runner_dir="$2" tmp_file="$3"
  if is_safe_path_tmp "$runner_dir" "$tmp_file" && [ ! -L "$tmp_file" ]; then
    as_user "$owner" rm -f -- "$tmp_file" 2>/dev/null || true
  fi
}

# Prepend the install directory to each runner's .path file, exactly like
# scripts/provision-host.sh does for the toolchain directories. The file is
# only rewritten when the directory is missing from it.
#
# The write is atomic (write to a temporary file, then rename) and it runs
# AS THE RUNNER USER: the runner reads this file when it starts a job, so a
# truncated file or a root-owned one breaks the next job.
ensure_runner_path() {
  local runner_dir path_file current bin_dir owner tmp_file mktemp_rc rc=0 owner_group has_homes=0
  if [ "${#RUNNER_HOME_LIST[@]}" -gt 0 ]; then
    for runner_dir in "${RUNNER_HOME_LIST[@]}"; do
      if [ -n "$runner_dir" ]; then
        has_homes=1
        break
      fi
    done
  fi
  [ "$has_homes" = "1" ] || return 0
  bin_dir="$(dirname "$INSTALL_PATH")"
  # The install directory has to exist before it goes into a .path file: a
  # dead entry costs every job on that runner a failed lookup, and the
  # guarantee the entry exists for ("the routine resolves by name") is
  # dead by default when the directory is missing.
  if [ ! -d "$bin_dir" ]; then
    log "WARN: the install directory $bin_dir does not exist; not adding it to any .path file"
    return 0
  fi
  for runner_dir in "${RUNNER_HOME_LIST[@]}"; do
    [ -n "$runner_dir" ] || continue
    if [ ! -d "$runner_dir" ]; then
      log "WARN: runner home $runner_dir does not exist; skipping it"
      continue
    fi
    path_file="$runner_dir/.path"
    [ -f "$path_file" ] || continue
    path_file_has "$path_file" "$bin_dir" && continue

    # The user the runner SERVICE runs as, not the owner of the runner
    # home. The two are the same except in the case this installer
    # repairs: a root-owned runner home, whose owner is root and whose
    # runner runs as somebody else. A .path file written as root is a
    # .path file the runner service cannot rewrite itself, and the
    # runner reads it when it starts a job.
    if ! owner_group="$(runner_owner_and_group "$runner_dir")"; then
      log "ERROR: the user that must own $runner_dir could not be determined"
      log "ERROR: leaving $path_file untouched rather than writing it as the wrong user"
      rc=1
      continue
    fi
    owner="${owner_group%% *}"

    current="$(cat "$path_file" 2>/dev/null || true)"
    # The temp file is created by the RUNNER USER, in the runner home,
    # under a name the installer alone picked: `$path_file.tmp.$$` is a
    # name every local user can guess, and the file it points at is
    # replaced by a rename. The same directory keeps the rename atomic.
    tmp_file=""
    mktemp_rc=0
    tmp_file="$(as_user "$owner" mktemp "$runner_dir/.path.XXXXXX" 2>/dev/null | tail -n 1)" || mktemp_rc=$?
    if [ "$mktemp_rc" -ne 0 ] || [ -z "$tmp_file" ] || [ -L "$tmp_file" ] || [ ! -f "$tmp_file" ]; then
      log "ERROR: could not create a temporary file in $runner_dir as $owner"
      if [ "$mktemp_rc" -eq 0 ]; then
        cleanup_path_tmp "$owner" "$runner_dir" "$tmp_file"
      fi
      rc=1
      continue
    fi
    if ! is_safe_path_tmp "$runner_dir" "$tmp_file"; then
      log "ERROR: invalid temporary file path $tmp_file"
      rc=1
      continue
    fi
    # Written as the runner user, so the runner owns the result and no
    # root-owned artefact is left behind. The single quotes are deliberate:
    # $1..$3 are expanded by that shell at runtime.
    #
    # An empty .path file gets the entry and nothing else: a trailing blank
    # line is a PATH fragment that does not exist.
    # runsvc.sh does `export PATH=$(cat .path)`. A newline is not a
    # separator, so a new line glued to the first old entry drops both
    # from PATH. Fold the existing body into the same colon-joined line.
    # shellcheck disable=SC2016
    if ! as_user "$owner" sh -c '
        folded=$(printf "%s" "$2" | tr "\n" ":")
        folded=${folded%:}
        folded=${folded#:}
        if [ -n "$folded" ]; then
          printf "%s:%s\n" "$1" "$folded" > "$3"
        else
          printf "%s\n" "$1" > "$3"
        fi
      ' sh "$bin_dir" "$current" "$tmp_file"; then
      log "ERROR: could not write $tmp_file as $owner"
      cleanup_path_tmp "$owner" "$runner_dir" "$tmp_file"
      rc=1
      continue
    fi
    # mktemp creates 0600; restore 0644 so .path keeps its expected mode.
    if ! as_user "$owner" chmod -- 0644 "$tmp_file"; then
      log "ERROR: could not set permissions on $tmp_file"
      cleanup_path_tmp "$owner" "$runner_dir" "$tmp_file"
      rc=1
      continue
    fi
    # rename(2) within the same directory is atomic: the runner either sees
    # the old file or the new one, never a half-written one.
    if ! as_user "$owner" mv -f -- "$tmp_file" "$path_file"; then
      log "ERROR: could not replace $path_file with $tmp_file"
      cleanup_path_tmp "$owner" "$runner_dir" "$tmp_file"
      rc=1
      continue
    fi
    log "updated $path_file (added $bin_dir)"
  done
  return "$rc"
}

# Create the directories a sandbox install writes into, so a verification
# run can complete end to end. Nothing outside the sandbox is touched.
sandbox_prepare() {
  local runner_dir
  [ "$SANDBOX" = "1" ] || return 0
  # Before mkdir, and again after: creating the missing component must
  # not turn an escape into a path the check now accepts.
  assert_sandbox_writes
  mkdir -p "$(dirname -- "$INSTALL_PATH")" "$UNIT_DIR"
  if [ "${#RUNNER_HOME_LIST[@]}" -gt 0 ]; then
    for runner_dir in "${RUNNER_HOME_LIST[@]}"; do
      [ -n "$runner_dir" ] || continue
      mkdir -p "$runner_dir"
    done
  fi
  assert_sandbox_writes
}

# The install itself. Enabling the timer and running the routine once are
# the only steps that need a live systemd, so a sandbox run skips them.
run_install() {
  sandbox_prepare
  install_script
  install_units
  fix_runner_ownership
  # Fail closed: a runner that cannot write its work directory (or whose
  # user cannot be switched to so the check could not run) is worse than
  # no install at all, so this must not report success.
  local verify_rc=0
  verify_runner_writable || verify_rc=$?
  if [ "$verify_rc" = "2" ]; then
    log "ERROR: install aborted — could not switch to the runner user to verify write permissions"
    exit 1
  elif [ "$verify_rc" -ne 0 ]; then
    log "ERROR: install aborted — the runner user cannot write its work directory"
    exit 1
  fi
  if ! ensure_runner_path; then
    log "WARN: at least one runner's .path file could not be updated"
    log "WARN: the runner service may not find the routine by name"
  fi
  if [ "$SANDBOX" = "1" ]; then
    log "sandbox mode: the timer was not enabled and the routine was not started"
    log "sandbox install complete (nothing outside $SANDBOX_ROOT_RESOLVED was touched)"
    return 0
  fi
  enable_timer
  run_once
  log "disk cleanup installed (timer enabled, routine verified)"
}

# Run the install when the script is executed. When it is sourced — the
# sandbox tests do that to exercise the .path handling in isolation —
# nothing is installed and the functions are simply available.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
case "$uname_s" in
  Linux)
    run_install
    log "the runner services were left running"
    ;;
  Darwin)
    if [ "$SANDBOX" = "1" ]; then
      log "sandbox mode: installing into $SANDBOX_ROOT_RESOLVED (macOS has no systemd)"
      run_install
    else
      log "macOS: systemd timers are Linux-only, nothing installed"
      log "macOS: the Linux runners live in the Colima VM — run this script there"
    fi
    ;;
  *)
    log "ERROR: unsupported OS '$uname_s' (expected Linux or Darwin)"
    exit 1
    ;;
esac
fi
