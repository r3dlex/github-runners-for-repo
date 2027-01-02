#!/usr/bin/env bash
#
# provision-host.sh — make a self-hosted runner host able to run the same
# jobs a GitHub-hosted runner can. GitHub-hosted runners ship with a full
# toolchain pre-installed; a bare self-hosted host (e.g. a fresh Colima VM)
# does not. Without this, jobs that call `npm`, `node`, or `pipx` fail with
# "command not found" on the self-hosted leg, and the wrapper pattern
# silently falls back to the GitHub-hosted leg on every run.
#
# This script is idempotent: it checks before it installs, so re-running it
# is safe and fast. It is invoked by `gh-runners provision`.
#
# ## How it is run
#
# It is normally run AS ROOT: the toolchain goes to /usr/local, the npm
# prefix has to be chowned, and the runner's `.path` file has to be
# written. Run as the runner user instead, every privileged step is
# escalated with sudo — interactively by default, so a watched
# invocation can answer the password prompt. `--non-interactive` turns
# the escalation into `sudo -n`, where a missing password fails the
# provisioning instead of hanging on a prompt.
#
# The runner user is NOT taken from $HOME: provisioning runs as root and
# root's home holds no runner directory. It is the owner of the runner
# home, and the runner home is named by the RUNNER_HOMES knob with
# ABSOLUTE paths (the same knob install-disk-cleanup.sh uses). A runner
# home owned by root is SKIPPED: root is not a runner user and a check
# that ran as root would pass for a binary the runner user cannot run.
# When no runner home other than a root-owned one exists the provisioning
# says so loudly and proves the install the other way round — the binary
# has to be executable by EVERY user on the host, because every job on
# the host runs it. The check never passes without proving something.
#
# What it ensures:
#   - Node.js + npm (Linux: the pinned official nodejs.org archive,
#     SHA-256-verified, replacing stale Node < 26 installations; macOS:
#     Homebrew)
#   - pnpm (via npm, into the same prefix; pinned by PNPM_VERSION)
#   - An npm global prefix the runner user can write to (Linux only — the
#     default /usr prefix is root-owned and breaks `npm install -g` with
#     EACCES for the non-root runner user). The prefix lives in the runner
#     user's own home: its bin directory has to be writable by the runner
#     user, and a shared /usr/local/bin would let a job replace the
#     host-wide GitHub CLI that lives next to it.
#   - pip + pipx (for Python tooling installed globally on the host)
#   - The GitHub CLI (gh). The GitHub-hosted images ship it pre-installed;
#     a bare self-hosted host does not, so a workflow that calls `gh api`
#     dies with "gh: command not found" (exit code 127) while the runner
#     itself looks healthy. On Linux the official release tarball is
#     installed to /usr/local/bin/gh — the architecture the host runs on
#     (arm64 or amd64) — which is root-owned and on the default GitHub
#     Actions job PATH. The release is pinned and the download is checked
#     against a recorded sha256 before it is unpacked: the binary ends up
#     root-owned and world executable, so every job on the host runs it.
#     The owner is ALWAYS root:root — never the user that happens to run
#     the provisioning — because a host-wide binary the runner user owns
#     is a binary every job on the host can replace.
#     The directory that holds the gh is CHECKED, not repaired: it has to
#     belong to root and may not be group or other writable, or only root
#     can replace the gh. A directory that fails the check is refused —
#     the provisioning does not take a host-wide directory over.
#     On macOS gh comes from Homebrew: the pinned release install is
#     Linux-only, and the Homebrew prefix is not on the Linux job PATH.
#     The prefix is added to the runner's .path file so the macOS jobs
#     find the Homebrew gh.
#   - uv (the Python package manager — installed by the official astral
#     installer to ~/.local/bin/uv and added to the user's shell rc)
#   - bun (the TypeScript runtime)
#   - archgate (ADR compliance CLI). The reviewed 0.63.0 release archive
#     is downloaded from archgate/cli (linux/x64, darwin/arm64) or the
#     org-published r3dlex/superman release (linux/arm64, where upstream
#     ships no binary), verified against the recorded archive sha256 —
#     and against the extracted binary sha256 on linux/arm64 — and
#     installed root-owned and world-executable at /usr/local/bin/archgate,
#     on the default job PATH, with ARCHGATE_BIN=/usr/local/bin/archgate
#     written to each runner home's .env file.
#   - Deno (pinned to the reviewed .superman/ci/tool-assets.json release,
#     verified by both archive and extracted-binary sha256, installed to
#     /usr/local/bin/deno and exposed via SUPERMAN_DENO_BIN in each
#     runner's .env file; never writes SUPERMAN_APP_KEY_PATH).
#   - superman (pinned to a 40-hex commit and recorded source-archive
#     sha256, unpacked under /usr/local/lib/superman and exposed on the
#     default CI job PATH via a startup-neutralized /usr/local/bin/superman
#     launcher).
#   - All installed user-local bin dirs are prepended to the runner's
#     `.path` file so the actions-runner service inherits them.
#
# ## The .path file is written atomically, and as the runner's owner
#
# The runner reads its `.path` file when it starts a job. A file that is
# truncated in place and rewritten therefore hands the next job a truncated
# or empty PATH, and the job loses uv, bun and archgate. The file is
# written to a temporary file in the same directory and renamed into place
# instead: a rename(2) within a directory is atomic, so the runner sees
# either the old file or the new one, never a half-written one.
#
# The write runs AS THE OWNER of the runner home, so the runner is never
# left with a root-owned `.path` file it cannot rewrite itself.
#
# The runner homes are enumerated explicitly (see ensure_user_path_in_runner
# below), and the enumeration can reach homes owned by OTHER users — the
# Linux fleet's runners live in the guest user's home while the provision
# runs as root. The entries written into such a home are derived from that
# home's own owner, so they point at the tools the user the runner runs as
# actually has.
#
set -euo pipefail

# Node.js on Linux comes from the PINNED official nodejs.org archive —
# the same reviewed 26.15.1 release the CI images pin — instead of
# NodeSource: a moving apt repository cannot be verified, and a stale
# Node < 26 installation already on the host has to be REPLACED, not
# logged past (issue #116: `superman doctor` failed on linux-x64 runners
# that had Node 22 installed while the provisioning said "already
# present"). The install replaces whatever the default job PATH resolves
# node to whenever its major is not the pinned major; the "already
# present" check is deliberately MAJOR-based (any 26.x is kept, the
# contract `superman doctor` checks), while a fresh install always lays
# down exactly the pinned 26.15.1 release.
NODE_VERSION="${NODE_VERSION-26.15.1}"
# The prefix the official archive is unpacked into (bin/node, lib/...).
NODE_INSTALL_ROOT="${NODE_INSTALL_ROOT:-/usr/local}"
PNPM_VERSION="${PNPM_VERSION:-12.29.0}"
# The npm prefix: where `npm install -g` puts its packages.
#
# It is NOT /usr/local. The bin dir of the prefix has to be writable by
# the runner user — that is what makes `npm install -g` work as that
# user — and /usr/local/bin also holds the host-wide GitHub CLI.
# unlink(2) and rename(2) are governed by the write permission on the
# CONTAINING DIRECTORY, not by the owner or the mode of the file inside
# it: a runner-writable /usr/local/bin lets the runner user delete
# /usr/local/bin/gh and replace it with anything at all, and the next
# job that calls `gh api` then runs the attacker's code with the job's
# own GITHUB_TOKEN.
#
# The prefix therefore defaults to a directory of the runner user's own
# home, and its bin dir is put on the runner PATH. Set NPM_PREFIX to
# move it; a prefix whose bin dir holds the GitHub CLI is refused.
NPM_PREFIX="${NPM_PREFIX:-}"
# The reviewed Archgate release, installed to /usr/local/bin/archgate
# (root-owned, 0755, on the default job PATH) and exposed to jobs as
# ARCHGATE_BIN in each runner home's .env file. The release is PINNED:
# the archive sha256 (and, on linux/arm64, the extracted binary sha256)
# is recorded in this file and the download is verified against it, so
# the install is reproducible and a tampered archive never reaches
# /usr/local/bin. ARCHGATE_VERSION=latest is refused — a release named
# at install time has no recorded digest.
ARCHGATE_INSTALL_PATH_EXPLICIT="${ARCHGATE_INSTALL_PATH:+1}"
ARCHGATE_VERSION="${ARCHGATE_VERSION-v0.63.0}"
ARCHGATE_INSTALL_PATH="${ARCHGATE_INSTALL_PATH:-/usr/local/bin/archgate}"
DEFAULT_ARCHGATE_INSTALL_PATH="$ARCHGATE_INSTALL_PATH"
# Where the GitHub CLI is installed and which release is installed. The
# release is PINNED: the sha256 of the asset is recorded in this file and
# the download is verified against it, so the install is reproducible and
# a tampered tarball never reaches /usr/local/bin. A release that has no
# recorded digest stops the install BEFORE the download.
#
# GH_VERSION=latest is refused. A release that is named at install time
# has no recorded digest, and the upstream checksum file is not an
# alternative: it arrives from the same origin as the tarball, so it
# cannot vouch for it. "Latest" would buy a moving target at the price
# of the guarantee — the two do not go together.
GH_INSTALL_PATH="${GH_INSTALL_PATH:-/usr/local/bin/gh}"
GH_VERSION="${GH_VERSION:-v2.103.3}"

# Pinned Deno runtime matching the reviewed .superman/ci/tool-assets.json
# contract. Both the release zip sha256 and the extracted binary sha256 are
# verified before installation, and SUPERMAN_DENO_BIN is written to each
# runner home's .env file (never SUPERMAN_APP_KEY_PATH — CI jobs must carry
# no secrets).
DENO_INSTALL_PATH_EXPLICIT="${DENO_INSTALL_PATH:+1}"
DENO_INSTALL_PATH="${DENO_INSTALL_PATH:-/usr/local/bin/deno}"
DEFAULT_DENO_INSTALL_PATH="$DENO_INSTALL_PATH"
DENO_VERSION="${DENO_VERSION:-v2.9.9}"

# Pinned Superman CLI source archive and startup-neutralized launcher on the
# default CI job PATH. SUPERMAN_COMMIT must be a full 40-character lowercase
# hex commit SHA paired with a recorded (or explicitly supplied 64-hex)
# SUPERMAN_SOURCE_SHA256; mutable refs such as latest, main or HEAD are
# refused before any download.
SUPERMAN_INSTALL_PATH_EXPLICIT="${SUPERMAN_INSTALL_PATH:+1}"
SUPERMAN_INSTALL_ROOT_EXPLICIT="${SUPERMAN_INSTALL_ROOT:+1}"
SUPERMAN_INSTALL_PATH="${SUPERMAN_INSTALL_PATH:-/usr/local/bin/superman}"
SUPERMAN_INSTALL_ROOT="${SUPERMAN_INSTALL_ROOT:-/usr/local/lib/superman}"
DEFAULT_SUPERMAN_INSTALL_PATH="$SUPERMAN_INSTALL_PATH"
DEFAULT_SUPERMAN_INSTALL_ROOT="$SUPERMAN_INSTALL_ROOT"
SUPERMAN_REPO="${SUPERMAN_REPO:-r3dlex/superman}"
SUPERMAN_COMMIT="${SUPERMAN_COMMIT:-6505e6b9400bc2c8fa5f8edb4c7deb2f7650a846}"
SUPERMAN_SOURCE_SHA256="${SUPERMAN_SOURCE_SHA256:-}"

# Candidate Homebrew prefix inspected by --user-mode on macOS. Defaults to
# Apple silicon Homebrew (/opt/homebrew); tests override it so sandbox runs
# never touch the host's real /opt/homebrew.
USER_MODE_HOMEBREW_PREFIX="${USER_MODE_HOMEBREW_PREFIX:-/opt/homebrew}"

# The runner homes on this host, as ABSOLUTE paths, separated by spaces.
# Same knob as install-disk-cleanup.sh uses, so an operator points both
# at the same place. Unset means "discover them" (see home_parents): a
# hardcoded fleet path would miss every other host, and a $HOME lookup
# misses them when provisioning runs as root.
#
# The list is resolved to absolute paths ONCE, by runner_home_dirs, and
# every consumer of it uses that function — so the knob and the
# enumeration cannot disagree about which file a runner home names.
RUNNER_HOMES="${RUNNER_HOMES:-}"

log() { printf '[provision] %s\n' "$*"; }

# A message that must not be swallowed by a command substitution. The
# caller captures stdout, so a message on stdout would end up in the
# captured value instead of reaching the operator.
log_stderr() { printf '[provision] %s\n' "$*" >&2; }

# The command used to escalate to root for the writes that need it. It is
# empty when the script already runs as root. It can be pinned from the
# environment — the tests set it to "env" so an install can run into a
# temporary directory without a password prompt.
#
# The name is namespaced on purpose: SUDO is a common environment
# variable, and an unrelated SUDO in the environment would silently
# reroute every privileged call in this script.
PROVISION_SUDO="${PROVISION_SUDO:-sudo}"
if [ "$(id -u)" -eq 0 ] && [ "$PROVISION_SUDO" = "sudo" ]; then
  PROVISION_SUDO=""
fi
DEFAULT_PROVISION_SUDO="$PROVISION_SUDO"

# Whether the escalation may prompt for a password. The documented flow is
# a watched invocation, so the default is interactive and a missing
# password prompt can be answered. --non-interactive turns it into
# `sudo -n`, where a missing password fails the provisioning instead of
# hanging on a prompt.
NON_INTERACTIVE=0
DOCTOR_PREREQS_ONLY=0
USER_MODE=0
USER_MODE_APPLIED=0
USER_MODE_PREFIX=""
USER_MODE_BIN_DIR=""

# Whether the escalation command is a real sudo. The flags that belong to
# sudo are only passed to it: a pinned escalation command — the tests pin
# $PROVISION_SUDO to "env" — is not sudo and does not know them.
is_sudo() {
  [ "${1##*/}" = "sudo" ]
}

usage() {
  log "usage: $0 [--non-interactive] [--doctor-prereqs-only] [--user-mode]"
  log "  --non-interactive      the privileged steps must not prompt for a password;"
  log "                         a missing password fails the provisioning instead"
  log "                         of hanging on a prompt"
  log "  --doctor-prereqs-only  provision and verify only checksum-locked Deno"
  log "                         (SUPERMAN_DENO_BIN), the reviewed Archgate"
  log "                         0.63.0 (ARCHGATE_BIN), and pinned superman on"
  log "                         PATH"
  log "  --user-mode            macOS (Darwin) only: provision without sudo into a"
  log "                         user-owned prefix (/opt/homebrew/bin when writable,"
  log "                         otherwise ~/.local/bin) instead of root-owned"
  log "                         /usr/local"
}

parse_args() {
  NON_INTERACTIVE=0
  DOCTOR_PREREQS_ONLY=0
  USER_MODE=0
  local arg
  for arg in "$@"; do
    case "$arg" in
      --non-interactive) NON_INTERACTIVE=1 ;;
      --doctor-prereqs-only) DOCTOR_PREREQS_ONLY=1 ;;
      --user-mode) USER_MODE=1 ;;
      -h | --help)
        usage
        exit 0
        ;;
      *)
        log "ERROR: unknown argument '$arg' (see --help)"
        usage
        exit 1
        ;;
    esac
  done
}

# Run a command as root when the script is not root already.
#
# The escalation is chosen HERE instead of being interpolated into the
# command line: an empty $PROVISION_SUDO used to leave the sudo flags
# behind, so `curl … | $PROVISION_SUDO -E bash -` became `-E bash -` and
# the shell reported "-E: command not found" every time the script ran as
# root — which is how `gh-runners provision` is normally run.
run_privileged() {
  if [ "${USER_MODE:-0}" = "1" ]; then
    log "ERROR: --user-mode runs without sudo (refusing privileged command: ${1:-})"
    return 1
  fi
  if [ -n "$PROVISION_SUDO" ]; then
    if is_sudo "$PROVISION_SUDO"; then
      if [ "$NON_INTERACTIVE" = "1" ]; then
        "$PROVISION_SUDO" -n "$@"
      else
        "$PROVISION_SUDO" "$@"
      fi
    else
      "$PROVISION_SUDO" "$@"
    fi
  else
    "$@"
  fi
}

# Put back the EXIT trap that was in place before one of this script's
# own was installed.
#
# `trap - EXIT` clears EVERY EXIT trap, so a caller that registered a
# cleanup of its own would lose it. The trap has to be restored BEFORE
# the script exits, not from inside the EXIT handler: a trap that is
# registered while the EXIT trap runs is never run itself.
restore_exit_trap() {
  trap - EXIT
  if [ -n "${1:-}" ]; then
    eval "$1"
  fi
}

uname_s="$(uname -s)"
uname_m="$(uname -m)"

# The PATH a GitHub Actions job gets by default. gh has to resolve from
# it, not just from the installer's PATH: the job runs as the runner
# user.
DEFAULT_JOB_PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# The user-local bin dirs that must end up on the runner's PATH, and the
# user they belong to.
#
# They are the dirs of the TOOL USER's home — the runner user — and NOT
# of the user that happens to run the provisioning: a tool in a home the
# job cannot read is a tool the job cannot run. When the provisioning
# runs as root, the dirs of root's home (/root/.local/bin and friends)
# are on the runner's PATH and reach nobody.
#
# The Homebrew prefix is in the list as well: on macOS the GitHub CLI
# comes from Homebrew, and that prefix is not on the default job PATH.
USER_BIN_DIRS=()
TOOL_USER=""
TOOL_HOME=""
TOOL_PATH=""

# The Homebrew prefix on this host: /opt/homebrew on Apple silicon,
# /usr/local on Intel. Empty when Homebrew is not installed.
#
# Homebrew is a macOS thing. On Linux the function would answer
# /usr/local and put the host's own binary directory on the runner
# PATH, where it does not belong.
homebrew_prefix() {
  [ "$uname_s" = "Darwin" ] || return 1
  if [ -d /opt/homebrew/bin ]; then
    printf '/opt/homebrew'
    return 0
  fi
  if [ -d /usr/local/bin ]; then
    printf '/usr/local'
    return 0
  fi
  return 1
}

# Resolve the tool user, its home and the bin dirs that hold the tools.
#
# The runner user is preferred: the tools belong to the account the
# jobs run as. When no runner home can be found the invoking user is
# used — that is the "provision as the runner user" flow, where the two
# are the same account and nothing moves.
resolve_tool_dirs() {
  local user home prefix
  TOOL_USER="$(id -un)"
  TOOL_HOME="$HOME"
  if [ "${USER_MODE:-0}" != "1" ]; then
    if user="$(runner_user)" && [ -n "$user" ]; then
      if home="$(user_home "$user")" && [ -n "$home" ]; then
        TOOL_USER="$user"
        TOOL_HOME="$home"
      fi
    fi
  elif [ -z "$TOOL_HOME" ]; then
    TOOL_HOME="$(user_home "$TOOL_USER" 2>/dev/null || true)"
  fi
  # The npm prefix belongs to the tool user as well: `npm install -g`
  # runs as that user, and the prefix is where it writes. It defaults
  # to a directory of that user's own home so it can never be the
  # directory that holds the host-wide GitHub CLI — see NPM_PREFIX.
  if [ -z "$NPM_PREFIX" ]; then
    NPM_PREFIX="$TOOL_HOME/.npm"
  fi
  USER_BIN_DIRS=(
    "$TOOL_HOME/.local/bin"
    "$TOOL_HOME/.bun/bin"
    "$NPM_PREFIX/bin"
  )
  if [ "${USER_MODE:-0}" = "1" ] && [ -n "${USER_MODE_BIN_DIR:-}" ]; then
    case ":$(IFS=:; echo "${USER_BIN_DIRS[*]}"):" in
      *":${USER_MODE_BIN_DIR}:"*) ;;
      *) USER_BIN_DIRS=("$USER_MODE_BIN_DIR" "${USER_BIN_DIRS[@]}") ;;
    esac
  fi
  if prefix="$(homebrew_prefix)"; then
    case ":$(IFS=:; echo "${USER_BIN_DIRS[*]}"):" in
      *":${prefix}/bin:"*) ;;
      *) USER_BIN_DIRS+=("$prefix/bin") ;;
    esac
  fi
  TOOL_PATH="$(IFS=:; echo "${USER_BIN_DIRS[*]}")"
}

ensure_user_path_in_shell_rc() {
  # Persist PATH additions so interactive shells and the `bash -lc` jobs
  # run by `actions/runner` see the new tools. Idempotent.
  #
  # The rc file belongs to the TOOL USER, so the tools are on the PATH
  # of the account that owns them.
  resolve_tool_dirs
  local rc_file
  for rc_file in "$TOOL_HOME/.bashrc" "$TOOL_HOME/.profile"; do
    [ -f "$rc_file" ] || continue
    if ! grep -qF "# runner-provision PATH" "$rc_file" 2>/dev/null; then
      as_tool_user bash -c 'printf "\n# runner-provision PATH\nexport PATH=\"%s:$PATH\"\n" "$1" >> "$2"' \
        _ "$TOOL_PATH" "$rc_file"
    fi
  done
}

# True when the fragment is already in the runner's .path file.
#
# The file holds one PATH fragment per line and colons are allowed inside a
# line, so the lines are folded into one colon-separated stream before the
# match. The fragment is compared as a FIXED string: a case pattern would
# treat ".", "*" or "[" in a home directory name as a glob.
#
# Same test as scripts/install-disk-cleanup.sh uses for the install
# directory. The two scripts keep their own copy on purpose: the installer
# and the routine are installed on the host separately, and neither may
# depend on a file the other does not bring along.
path_file_has() {
  local path_file="$1" fragment="$2"
  grep -Fxq -- "$fragment" "$path_file" 2>/dev/null && return 0
  grep -Fq -- ":${fragment}:" <<<":$(tr '\n' ':' <"$path_file" 2>/dev/null):" && return 0
  return 1
}

# The user that owns a directory. GNU stat and BSD stat spell this
# differently, and the provision runs on both, so both are tried. Never
# hardcoded: the runner service runs as the owner of its runner home.
dir_owner() {
  local dir="$1" owner numeric
  owner="$(stat -c '%U' "$dir" 2>/dev/null || true)"
  if [ -z "$owner" ]; then
    owner="$(stat -f '%Su' "$dir" 2>/dev/null || true)"
  fi
  if [ -z "$owner" ] || [ "$owner" = "UNKNOWN" ]; then
    numeric="$(stat -c '%u' "$dir" 2>/dev/null || true)"
    if [ -z "$numeric" ]; then
      numeric="$(stat -f '%u' "$dir" 2>/dev/null || true)"
    fi
    [ -n "$numeric" ] && owner="$numeric"
  fi
  printf '%s' "$owner"
}

# The home parents that are scanned for runner homes, one per line.
#
# Only the parent of THIS platform is scanned by default: on macOS /home is
# an autofs mount, and a glob under it blocks until the automounter gives
# up, so a provision that scans both parents hangs on the macOS runners.
# The macOS runners live under /Users, the Linux fleet under /home.
#
# An EXPLICITLY EMPTY RUNNER_HOME_PARENTS means "scan nothing": the
# operator has said where the runner homes are not. An unset variable
# means "use the platform default".
home_parents() {
  local -a parents=()
  if [ -n "${RUNNER_HOME_PARENTS+x}" ]; then
    read -r -a parents <<<"$RUNNER_HOME_PARENTS" || true
  elif [ "$(uname -s)" = "Darwin" ]; then
    parents=(/Users)
  else
    parents=(/home)
  fi
  [ "${#parents[@]}" -gt 0 ] || return 0
  printf '%s\n' "${parents[@]}"
}

ensure_user_path_in_runner() {
  # The actions-runner service uses the .path file in the runner dir to
  # set PATH. Prepend our user-local bin dirs so the service can find
  # uv, bun and the npm prefix (archgate is installed host-wide at
  # /usr/local/bin/archgate on the default job PATH).
  #
  # The runner home is NOT necessarily under $HOME. A root-run provision has
  # HOME=/root, while the fleet's Linux runners live in the guest user's
  # home (/home/<user>/actions-runner*), so the old "$HOME"/actions-runner*
  # glob matched nothing and the runner's .path file was NEVER updated.
  #
  # The runner homes are enumerated by runner_home_dirs, which is the
  # ONE enumeration of them:
  #
  #   - $RUNNER_HOMES, the space separated list the disk cleanup routine
  #     uses, when the operator sets it. The list is split on WHITESPACE,
  #     so a runner home whose path contains a space cannot be named here;
  #   - the runner dirs directly under $HOME (the macOS layout);
  #   - the runner dirs one level below a home parent (the Linux fleet
  #     layout: /home/<user>/actions-runner*). The parents are overridable
  #     with $RUNNER_HOME_PARENTS. An explicitly empty list scans nothing.
  #
  # Only the home parent of THIS platform is scanned: on macOS /home is an
  # autofs mount, and a glob under it blocks until the automounter gives up.
  #
  # The bin dirs are derived from the OWNER's passwd home (falling back
  # to the directory above the runner dir) — and not from $HOME — so
  # both /home/<user>/actions-runner* and a runner home that IS the
  # user's home (/home/runner on arm64-mini-*) resolve to the owner's
  # real tool dirs.
  local runner_dir owner_home current d path_file owner tmp_file
  local -a bin_dirs=() missing=()

  while IFS= read -r runner_dir; do
    [ -n "$runner_dir" ] || continue
    # The enumeration hands out ABSOLUTE paths: the .path file is
    # rewritten through as_user, which starts the command in the owner's
    # home, so a relative path would land there.
    path_file="$runner_dir/.path"
    [ -f "$path_file" ] || continue
    # The owner home is the owner's PASSWD home when it resolves (issue
    # #116: the minis' runner home IS /home/runner itself, and the
    # parent would be /home, pointing the entries at /home/.local/bin
    # and nothing else). The parent of the runner dir is the fallback,
    # and it is resolved PHYSICALLY: on the Linux fleet
    # /home/<user>.linux is a symlink to /home/<user>.guest, so the scan
    # above finds the SAME runner twice. With the symlinked name the bin
    # dirs are spelled differently and the fragments are prepended
    # again. The legacy ~/.archgate/bin is deliberately NOT on the list
    # any more: nothing installs there since the reviewed-release
    # change, and a pre-pin archgate in it would shadow the reviewed
    # /usr/local/bin/archgate on the job PATH.
    owner="$(dir_owner "$runner_dir")"
    if [ -z "$owner" ]; then
      log "WARN: cannot determine the owner of $runner_dir; leaving $path_file untouched"
      continue
    fi
    owner_home=""
    if [ "$owner" != "root" ] && declare -F user_home >/dev/null 2>&1; then
      owner_home="$(user_home "$owner" 2>/dev/null || true)"
    fi
    if [ -z "$owner_home" ] || [ ! -d "$owner_home" ]; then
      owner_home="$(dirname "$runner_dir")"
    fi
    owner_home="$(cd "$owner_home" 2>/dev/null && pwd -P)" || owner_home="$(dirname "$runner_dir")"
    bin_dirs=(
      "$owner_home/.local/bin"
      "$owner_home/.bun/bin"
    )
    # Optional extras. The path tests extract this function on its own, so
    # these are added only when the rest of the script has defined them.
    # A hardcoded extra directory would grow a .path file the tests have
    # already filled with the dirs above.
    if [ -n "${NPM_PREFIX:-}" ]; then
      bin_dirs+=("$NPM_PREFIX/bin")
    fi
    if declare -F homebrew_prefix >/dev/null 2>&1; then
      local prefix
      if prefix="$(homebrew_prefix 2>/dev/null)" && [ -n "$prefix" ]; then
        bin_dirs+=("$prefix/bin")
      fi
    fi
    if [ "${USER_MODE:-0}" = "1" ] && [ -n "${USER_MODE_BIN_DIR:-}" ]; then
      local existing_bin user_bin_phys="" existing_phys=""
      if [ -d "$USER_MODE_BIN_DIR" ]; then
        user_bin_phys="$( (cd "$USER_MODE_BIN_DIR" 2>/dev/null && pwd -P) || true )"
      fi
      local -a reordered=("$USER_MODE_BIN_DIR")
      for existing_bin in "${bin_dirs[@]}"; do
        if [ "$existing_bin" = "$USER_MODE_BIN_DIR" ]; then
          continue
        fi
        if [ -n "$user_bin_phys" ] && [ -d "$existing_bin" ]; then
          existing_phys="$( (cd "$existing_bin" 2>/dev/null && pwd -P) || true )"
          if [ -n "$existing_phys" ] && [ "$existing_phys" = "$user_bin_phys" ]; then
            continue
          fi
        fi
        reordered+=("$existing_bin")
      done
      bin_dirs=("${reordered[@]}")
    fi
    current="$(cat "$path_file" 2>/dev/null || true)"
    missing=()
    for d in "${bin_dirs[@]}"; do
      path_file_has "$path_file" "$d" || missing+=("$d")
    done
    local promote_user_bin=""
    if [ "${USER_MODE:-0}" = "1" ] && [ -n "${USER_MODE_BIN_DIR:-}" ]; then
      local folded_curr
      folded_curr="$(printf '%s' "$current" | tr '\n' ':')"
      folded_curr="${folded_curr#:}"
      folded_curr="${folded_curr%:}"
      if [ "${folded_curr%%:*}" != "$USER_MODE_BIN_DIR" ] || [ "${#missing[@]}" -gt 0 ]; then
        promote_user_bin="$USER_MODE_BIN_DIR"
      fi
    fi
    if [ "${#missing[@]}" -gt 0 ] || [ -n "$promote_user_bin" ]; then
      local prepend
      if [ -n "$promote_user_bin" ]; then
        local -a prepend_dirs=("$promote_user_bin")
        if [ "${#missing[@]}" -gt 0 ]; then
          for d in "${missing[@]}"; do
            [ "$d" = "$promote_user_bin" ] || prepend_dirs+=("$d")
          done
        fi
        prepend="$(IFS=:; echo "${prepend_dirs[*]}")"
      else
        prepend="$(IFS=:; echo "${missing[*]}")"
      fi

      # Written to a temporary file in the SAME directory and renamed into
      # place, as the owner of the runner home. A truncate-in-place hands
      # the next job an empty PATH. A rename(2) within the directory is
      # atomic. An empty .path file gets the entries and nothing else.
      tmp_file="$path_file.provision.$$"
      # shellcheck disable=SC2016
      # runsvc.sh does PATH=$(cat .path). A newline is not a separator,
      # so the last new dir and the first old entry would leave PATH.
      if ! as_user "$owner" sh -c '
          set -f
          folded=$(printf "%s" "$2" | tr "\n" ":")
          folded=${folded%:}
          folded=${folded#:}
          if [ -n "$4" ] && [ -n "$folded" ]; then
            cleaned=""
            old_ifs="$IFS"
            IFS=":"
            for seg in $folded; do
              [ -n "$seg" ] || continue
              [ "$seg" = "$4" ] && continue
              if [ -n "$cleaned" ]; then
                cleaned="${cleaned}:${seg}"
              else
                cleaned="$seg"
              fi
            done
            IFS="$old_ifs"
            folded="$cleaned"
          fi
          if [ -n "$folded" ]; then
            printf "%s:%s\n" "$1" "$folded" > "$3"
          else
            printf "%s\n" "$1" > "$3"
          fi
        ' sh "$prepend" "$current" "$tmp_file" "$promote_user_bin"; then
        log "ERROR: could not write $tmp_file as $owner; leaving $path_file untouched"
        rm -f "$tmp_file" 2>/dev/null || true
        continue
      fi
      if ! as_user "$owner" mv -f -- "$tmp_file" "$path_file"; then
        log "ERROR: could not replace $path_file; leaving it untouched"
        rm -f "$tmp_file" 2>/dev/null || true
        continue
      fi
      if [ "${#missing[@]}" -gt 0 ]; then
        log "updated $path_file (added $(IFS=,; echo "${missing[*]}"))"
      else
        log "updated $path_file (promoted $promote_user_bin)"
      fi
    fi
  done < <(runner_home_dirs)
}

# The pinned Node.js release for Linux hosts. Fresh and replacement
# installs lay down the reviewed 26.15.1 archive (digest-verified below),
# while idempotence checks major 26 (the contract `superman doctor`
# expects); a version without a recorded digest is refused before
# anything is downloaded.
node_version() {
  if [ -z "$NODE_VERSION" ]; then
    log_stderr "ERROR: NODE_VERSION is empty: the Node install is pinned"
    log_stderr "ERROR: set NODE_VERSION to a release recorded in node_expected_sha256"
    return 1
  fi
  if [ "$NODE_VERSION" = "latest" ]; then
    log_stderr "ERROR: NODE_VERSION=latest is not supported: the Node install is pinned"
    log_stderr "ERROR: set NODE_VERSION to a release recorded in node_expected_sha256"
    return 1
  fi
  printf '%s' "${NODE_VERSION#v}"
}

node_platform() {
  case "${uname_s}-${uname_m}" in
    Linux-x86_64 | Linux-amd64) printf 'linux-x64' ;;
    Linux-aarch64 | Linux-arm64) printf 'linux-arm64' ;;
    *)
      log_stderr "ERROR: unsupported platform '${uname_s}/${uname_m}' for the pinned Node install"
      return 1
      ;;
  esac
}

# Exact archive sha256 pins for the official nodejs.org release
# (node-v<version>-linux-<arch>.tar.xz), matching the CI images.
node_expected_sha256() {
  local version="$1" platform="$2"
  case "${version}-${platform}" in
    26.15.1-linux-x64)
      printf '382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae'
      ;;
    26.15.1-linux-arm64)
      printf '47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420'
      ;;
    *)
      return 1
      ;;
  esac
}

# The major of a node binary's --version output ("v26.15.1" -> "26").
node_binary_major() {
  local out
  out="$("$1" --version 2>/dev/null)" || return 1
  case "$out" in
    v[0-9]*) printf '%s' "${out#v}" | cut -d. -f1 ;;
    *) return 1 ;;
  esac
}

# Install the pinned official Node archive into NODE_INSTALL_ROOT.
#
# The extraction is privileged, so the tree lands root-owned on a real
# host; a previous different-version tree under the same root is removed
# first so no stale npm/corepack files linger under the new one, and
# /usr/local/bin/node shadows any older NodeSource/apt install in
# /usr/bin on the default job PATH (that is the "replace stale Node < 26"
# contract: the pinned binary wins PATH resolution, cleanly).
install_node_release() {
  local tmpdir="$1" version="$2" platform="$3"
  local asset url expected actual node_arch

  node_arch="${platform#linux-}"
  asset="node-v${version}-linux-${node_arch}.tar.xz"
  url="https://nodejs.org/dist/v${version}/${asset}"
  expected="$(node_expected_sha256 "$version" "$platform")"
  if ! download_https_file "$url" "$tmpdir/$asset"; then
    log "ERROR: the download of $asset failed"
    return 1
  fi
  if ! actual="$(file_sha256 "$tmpdir/$asset")"; then
    log "ERROR: could not compute the sha256 of $asset"
    return 1
  fi
  if [ "$actual" != "$expected" ]; then
    log "ERROR: sha256 mismatch for $asset"
    log "ERROR: expected $expected"
    log "ERROR: got      $actual"
    return 1
  fi
  log "verified: $asset matches archive sha256 $actual"

  if ! assert_dir_root_protected "$NODE_INSTALL_ROOT" "node"; then
    log "ERROR: Node was not installed into a root-protected directory"
    return 1
  fi
  if ! command -v xz >/dev/null 2>&1; then
    # tar -xJf needs xz; a bare host may not ship it.
    if ! run_privileged apt-get install -y xz-utils; then
      log "ERROR: could not install xz-utils to unpack $asset"
      return 1
    fi
  fi
  # Unpack into the tmpdir FIRST and run the unpacked node once: a
  # corrupt archive, a missing xz or a disk-full failure has to leave
  # the existing tree completely untouched. Only the trees the official
  # archive owns (bin, lib/node_modules/{npm,corepack}, include, share)
  # are replaced — an operator's own `npm install -g` packages under
  # ${NODE_INSTALL_ROOT}/lib/node_modules are NOT the archive's to
  # delete. The swap itself is a best-effort extract-after-remove: the
  # single-binary installers stage and rename, but /usr/local is shared
  # with every other host tool, so a whole-tree rename is not possible
  # here; the pre-verified second extraction is the damage window.
  local unpack_root staged_node staged_out candidate
  unpack_root="$tmpdir/node-unpack"
  mkdir -p "$unpack_root"
  if ! tar -xJf "$tmpdir/$asset" -C "$unpack_root"; then
    log "ERROR: could not unpack $asset (the existing tree is untouched)"
    return 1
  fi
  staged_node=""
  for candidate in "$unpack_root"/node-*/bin/node; do
    if [ -x "$candidate" ]; then
      staged_node="$candidate"
      break
    fi
  done
  if [ -z "$staged_node" ] ||
    ! staged_out="$("$staged_node" --version 2>/dev/null)" ||
    [ "$staged_out" != "v${version}" ]; then
    log "ERROR: the unpacked node binary does not run or reports the wrong version (the existing tree is untouched)"
    return 1
  fi
  run_privileged rm -rf \
    "${NODE_INSTALL_ROOT}/lib/node_modules/npm" \
    "${NODE_INSTALL_ROOT}/lib/node_modules/corepack" \
    "${NODE_INSTALL_ROOT}/include/node"
  if ! run_privileged mkdir -p "$NODE_INSTALL_ROOT"; then
    log "ERROR: could not create $NODE_INSTALL_ROOT"
    return 1
  fi
  if ! run_privileged tar -xJf "$tmpdir/$asset" -C "$NODE_INSTALL_ROOT" \
    --strip-components=1 --no-same-owner; then
    log "ERROR: could not unpack $asset into $NODE_INSTALL_ROOT"
    return 1
  fi
}

ensure_node_linux() {
  local version platform expected_major resolved="" major=""
  if ! version="$(node_version)"; then
    exit 1
  fi
  if ! platform="$(node_platform)"; then
    exit 1
  fi
  expected_major="${version%%.*}"
  if ! node_expected_sha256 "$version" "$platform" >/dev/null; then
    log "ERROR: no pinned sha256 for Node ${version} ${platform}"
    log "ERROR: record the archive digest from the reviewed release"
    exit 1
  fi
  if ! assert_host_install_path_on_job_path "${NODE_INSTALL_ROOT}/bin/node" "node"; then
    exit 1
  fi

  resolved=""
  if resolved="$(job_path_binary node)"; then
    major="$(node_binary_major "$resolved")" || major=""
    if [ "$major" = "$expected_major" ]; then
      log "node $("$resolved" --version) already on the job PATH at $resolved (major ${expected_major})"
    fi
  fi
  if [ -z "$major" ] || [ "$major" != "$expected_major" ]; then
    if [ -n "$resolved" ]; then
      log "replacing the node at $resolved (major ${major:-unknown}, expected major ${expected_major})"
    else
      log "installing Node.js ${version} (${platform}) into ${NODE_INSTALL_ROOT}"
    fi
    local tmpdir previous_exit_trap
    tmpdir="$(mktemp -d)"
    previous_exit_trap="$(trap -p EXIT)"
    # shellcheck disable=SC2064
    trap "rm -rf '$tmpdir'" EXIT
    if ! install_node_release "$tmpdir" "$version" "$platform"; then
      rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
      restore_exit_trap "$previous_exit_trap"
      exit 1
    fi
    rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
    restore_exit_trap "$previous_exit_trap"
    resolved="$(job_path_binary node)"
    if [ -z "$resolved" ]; then
      log "ERROR: node is still not on the default job PATH after the install"
      exit 1
    fi
    major="$(node_binary_major "$resolved")" || major=""
    if [ "$major" != "$expected_major" ]; then
      log "ERROR: the default job PATH resolves node to $resolved (major ${major:-unknown})"
      log "ERROR: an older Node earlier on the PATH is shadowing the pinned install"
      exit 1
    fi
    log "node $("$resolved" --version) installed at $resolved"
  fi

  # The default npm prefix (/usr) is root-owned, so `npm install -g` fails
  # with EACCES for the runner user. Point the prefix at a directory the
  # runner user owns and is already on PATH.
  #
  # The owner is the TOOL USER — the runner user — and not the user that
  # runs the provisioning: the jobs run `npm install -g` as the runner
  # user, and a prefix that belongs to root is a prefix nobody can write
  # to.
  resolve_tool_dirs
  local user group npm_bin
  user="$TOOL_USER"
  group="$(id -gn "$user" 2>/dev/null || id -gn)"
  npm_bin="${NPM_PREFIX}/bin"
  # The bin dir of the prefix is made writable by the runner user, so
  # that `npm install -g` works as that user. That is only safe when the
  # dir does not also hold a host-wide binary: the write permission on
  # the CONTAINING DIRECTORY is what decides whether the gh inside it can
  # be deleted and replaced. A prefix that shares its bin dir with the
  # GitHub CLI is refused instead of silently handing the gh to the
  # runner user.
  if dir_holds_the_gh "$npm_bin"; then
    log "ERROR: the npm prefix $NPM_PREFIX puts its binaries in $npm_bin"
    log "ERROR: that directory holds the host-wide GitHub CLI ($GH_INSTALL_PATH)"
    log "ERROR: making it writable by $user would let a job replace the gh"
    log "ERROR: set NPM_PREFIX to a directory that is not shared with the host binaries"
    exit 1
  fi
  if dir_holds_host_binary "$npm_bin" "$DENO_INSTALL_PATH" ||
    dir_holds_host_binary "$npm_bin" "$SUPERMAN_INSTALL_PATH" ||
    dir_holds_host_binary "$npm_bin" "$ARCHGATE_INSTALL_PATH" ||
    dir_holds_host_binary "$npm_bin" "${NODE_INSTALL_ROOT}/bin/node"; then
    log "ERROR: the npm prefix $NPM_PREFIX puts its binaries in $npm_bin"
    log "ERROR: that directory holds a protected host-wide binary (deno, superman, archgate or node)"
    log "ERROR: making it writable by $user would let a job replace a host-wide CLI"
    log "ERROR: set NPM_PREFIX to a directory that is not shared with the host binaries"
    exit 1
  fi
  run_privileged mkdir -p "${NPM_PREFIX}/lib/node_modules" "$npm_bin"
  run_privileged chown -R "${user}:${group}" "${NPM_PREFIX}/lib/node_modules" "$npm_bin"
  as_tool_user npm config set prefix "${NPM_PREFIX}"
  log "npm global prefix set to ${NPM_PREFIX} (owned by ${user})"
}

ensure_node_macos() {
  if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1; then
    log "node $(node --version) / npm $(npm --version) already present"
    return
  fi
  if ! command -v brew >/dev/null 2>&1; then
    log "ERROR: Homebrew not found; install it from https://brew.sh then re-run"
    exit 1
  fi
  log "installing Node.js via Homebrew"
  # Homebrew refuses to run as root, so the documented root flow has to
  # install as the tool user.
  as_tool_user brew install node
}

# pnpm is the package manager the consuming repositories pin in
# package.json (packageManager field). GitHub-hosted runners ship it
# pre-installed; a bare self-hosted host does not, so the pnpm install
# step in CI dies with "pnpm: command not found" (exit 127).
#
# Installed as the tool user through npm, into the same prefix that
# ensure_node_linux repoints (or the Homebrew prefix on macOS): the
# prefix bin directory is already on the runner PATH via USER_BIN_DIRS
# and the .path file, so no extra PATH wiring is needed.
ensure_pnpm() {
  resolve_tool_dirs
  if command -v pnpm >/dev/null 2>&1; then
    log "pnpm $(pnpm --version) already present"
    return
  fi
  log "installing pnpm ${PNPM_VERSION} via npm"
  as_tool_user npm install -g "pnpm@${PNPM_VERSION}"
}

ensure_pipx_linux() {
  if command -v pipx >/dev/null 2>&1; then
    log "pipx already present"
    return
  fi
  log "installing python3-pip + pipx"
  run_privileged apt-get install -y python3-pip pipx
  pipx ensurepath >/dev/null 2>&1 || true
}

ensure_pipx_macos() {
  if command -v pipx >/dev/null 2>&1; then
    log "pipx already present"
    return
  fi
  if command -v brew >/dev/null 2>&1; then
    log "installing pipx via Homebrew"
    as_tool_user brew install pipx
    as_tool_user pipx ensurepath >/dev/null 2>&1 || true
  else
    log "WARN: Homebrew not found; skipping pipx"
  fi
}

# The GitHub CLI release to install. The version is pinned by default.
#
# A release that is named at install time has no recorded digest, and
# the upstream checksum file cannot stand in for one: it arrives from
# the same origin as the tarball. "Latest" is therefore refused rather
# than installed on a weaker guarantee.
#
# The diagnostic goes to STDERR: the caller captures stdout in a command
# substitution, so a message on stdout would be swallowed into the
# captured value and the operator would see a bare exit code with no
# explanation at all.
gh_version() {
  if [ "$GH_VERSION" = "latest" ]; then
    log_stderr "ERROR: GH_VERSION=latest is not supported: the GitHub CLI install is pinned"
    log_stderr "ERROR: a release that is named at install time has no recorded sha256"
    log_stderr "ERROR: set GH_VERSION to a release whose digest is recorded in gh_expected_sha256"
    return 1
  fi
  printf '%s' "${GH_VERSION#v}"
}

# True when the on-disk file is a regular file whose bytes are the pinned
# binary. A symlink is not: hashing it follows the link, and the caller
# must not treat the target as the installed gh.
gh_file_matches_pin() {
  local version="$1" arch="$2" actual expected
  [ -f "$GH_INSTALL_PATH" ] || return 1
  [ -L "$GH_INSTALL_PATH" ] && return 1
  expected="$(gh_binary_sha256 "$version" "$arch" || true)"
  [ -n "$expected" ] || return 1
  actual="$(file_sha256 "$GH_INSTALL_PATH")" || return 1
  [ "$actual" = "$expected" ]
}

# The asset architecture for the host. The CLI publishes linux_arm64 and
# linux_amd64; the runner fleet is aarch64.
#
# The diagnostic goes to STDERR: the caller captures stdout in a command
# substitution, so a message on stdout would be swallowed into the
# captured value and the operator would see a bare exit code with no
# explanation at all.
gh_linux_arch() {
  case "$uname_m" in
    aarch64 | arm64) printf 'arm64' ;;
    x86_64 | amd64) printf 'amd64' ;;
    *)
      printf '[provision] ERROR: unsupported architecture %s for the GitHub CLI install\n' \
        "'$uname_m'" >&2
      exit 1
      ;;
  esac
}

# The sha256 of the pinned release assets, keyed by version and
# architecture.
#
# These digests are the ones upstream publishes in
# gh_<version>_checksums.txt, recorded here so the download is checked
# against a constant this repository controls. A checksum file fetched
# from the same origin as the tarball proves nothing on its own: it can
# be tampered with together with the asset it describes.
#
# A version that is not listed here has no trusted digest, and a release
# without a trusted digest is not installed: the next maintainer action,
# bumping GH_VERSION, must not silently swap the trust anchor for one
# that arrives from the same origin as the tarball.
gh_expected_sha256() {
  local version="$1" arch="$2"
  case "${version}-${arch}" in
    2.103.3-arm64)
      printf 'ee32df2323c8847f5fac6cb6b4b69ca75828e9329a8f22f677021f7b3306ce63'
      ;;
    2.103.3-amd64)
      printf '4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d'
      ;;
    *)
      return 1
      ;;
  esac
}

# The sha256 of the gh BINARY inside the pinned release tarball.
#
# The tarball digest above cannot answer "is the file already on disk the
# pinned binary". A version string cannot either: the file is executed to
# obtain it, and a script that prints the right version is then kept and
# chowned root:root. The binary digest is recorded so an already-installed
# file can be checked without executing it and without downloading the
# release again. Computed from the official v2.103.3 linux assets.
gh_binary_sha256() {
  local version="$1" arch="$2"
  case "${version}-${arch}" in
    2.103.3-arm64)
      printf 'a82a52e1bbe05bcd485f8cbbd5aa67e11a76fce6bdad394a2d179e1c24cfe367'
      ;;
    2.103.3-amd64)
      printf 'b768184570b12536be4ac1528893f6340d1c6a7b40b56ad45bca9cd0e87ad34d'
      ;;
    *)
      return 1
      ;;
  esac
}

# The sha256 of the upstream CHECKSUM FILE of a pinned release.
#
# The checksum file is fetched only as corroboration for the digest
# recorded above, and it arrives from the same origin as the asset — so
# the file itself is pinned here as well. A file that is not the one
# this repository recorded is not trusted to corroborate anything: the
# recorded asset digest still decides, and the install continues.
#
# The recorded file is the one this repository keeps next to this
# script; the script itself records only its digest. The file is read by
# the test, never by the install.
gh_checksums_sha256() {
  local version="$1"
  case "$version" in
    2.103.3)
      printf 'f756e7859d90dbb5e85aae5194206c37da220bec9bac23d3d659078a8e766fdc'
      ;;
    *)
      return 1
      ;;
  esac
}

# The sha256 of a file. GNU coreutils and the BSD tools spell this
# differently and the script runs on both.
file_sha256() {
  local file="$1" out
  if command -v sha256sum >/dev/null 2>&1; then
    out="$(sha256sum "$file")" || return 1
  elif command -v shasum >/dev/null 2>&1; then
    out="$(shasum -a 256 "$file")" || return 1
  else
    log "ERROR: no sha256sum or shasum on this host; cannot verify the download"
    return 1
  fi
  # Both print "<digest>  <file>"; the digest is the first field.
  printf '%s' "${out%% *}"
}

# The sha256 upstream publishes for an asset, read from the release's
# checksum file. This is corroboration only — the file arrives from the
# same origin as the asset. Fails when the file cannot be fetched, when
# it is not the file this repository recorded, or when it has no entry
# for the asset.
upstream_sha256() {
  local tmpdir="$1" version="$2" asset="$3" sums candidate digest name
  sums="$tmpdir/checksums.txt"
  if ! curl -fsSL \
    "https://github.com/cli/cli/releases/download/v${version}/gh_${version}_checksums.txt" \
    -o "$sums"; then
    return 1
  fi
  # A pinned release has a pinned checksum FILE as well. A file that is
  # not the recorded one — a re-published checksum, or a tampered one —
  # is not used to corroborate anything: the recorded asset digest
  # decides, and the install continues on it.
  local pinned recorded
  pinned="$(gh_checksums_sha256 "$version" || true)"
  if [ -n "$pinned" ]; then
    recorded="$(file_sha256 "$sums" || true)"
    if [ "$recorded" != "$pinned" ]; then
      # The messages go to stderr: the caller captures stdout, and a
      # message on stdout would end up in the captured digest.
      log_stderr "WARN: the upstream checksum file for $version is not the one this repository recorded"
      log_stderr "WARN: it is not used to corroborate the digest; the recorded digest decides"
      return 1
    fi
  fi
  while IFS= read -r candidate; do
    # The line is "<digest>  <asset>"; the asset name has to match
    # exactly, a prefix is not enough.
    read -r digest name <<<"$candidate"
    if [ "$name" = "$asset" ]; then
      printf '%s' "$digest"
      return 0
    fi
  done <"$sums"
  return 1
}

# Verify a downloaded release asset before anything is unpacked.
#
# The digest that decides is the constant recorded in this file; the
# upstream checksum file only corroborates it. Fails closed — a missing
# digest, an unreadable file or a mismatch all stop the install before
# the archive is unpacked and before the binary is written.
#
# The recorded digest is the ONLY anchor. The upstream checksum file is
# fetched from the same origin as the asset, so it catches a broken
# download but not a compromised release: it may disagree with the
# recorded digest (and then the install stops), but it may never stand
# in for one. A release that is not recorded is not installed.
verify_gh_asset() {
  local tmpdir="$1" file="$2" version="$3" arch="$4" asset="$5"
  local actual expected upstream
  if ! actual="$(file_sha256 "$file")"; then
    log "ERROR: could not compute the sha256 of $asset"
    return 1
  fi

  expected="$(gh_expected_sha256 "$version" "$arch" || true)"

  if [ -z "$expected" ]; then
    log "ERROR: no pinned sha256 for the GitHub CLI ${version} ${arch} asset"
    log "ERROR: add the digest to gh_expected_sha256 for ${version} ${arch}"
    return 1
  fi

  upstream="$(upstream_sha256 "$tmpdir" "$version" "$asset" || true)"

  # The digest that decides.
  if [ "$actual" != "$expected" ]; then
    log "ERROR: sha256 mismatch for $asset"
    log "ERROR: expected $expected"
    log "ERROR: got      $actual"
    return 1
  fi

  # Corroboration: the upstream checksum file has to agree with the digest
  # the install just checked the download against. The file is the one
  # this repository recorded (see upstream_sha256), so a disagreement
  # means the recorded digest and the recorded file disagree with EACH
  # OTHER — one of the two is wrong, and the install stops.
  if [ -z "$upstream" ]; then
    log "WARN: could not use the upstream checksum file for $asset; the pinned digest was used"
  elif [ "$upstream" != "$expected" ]; then
    log "ERROR: the upstream checksum file disagrees with the recorded sha256 for $asset"
    log "ERROR: upstream $upstream, recorded $expected"
    return 1
  fi

  log "verified: $asset matches sha256 $actual"
}

# Download, verify, unpack and install the GitHub CLI release.
#
# Every step is checked and reported: the caller runs this under `if !`,
# which suspends `set -e` for the whole function, so a step that is not
# checked would fail silently. It returns non-zero instead of exiting, so
# the caller can put the caller's EXIT trap back before the script leaves.
install_gh_release() {
  local tmpdir="$1" version="$2" arch="$3" asset="$4" url="$5"
  local binary

  if ! curl -fsSL "$url" -o "$tmpdir/$asset"; then
    log "ERROR: the download of $asset failed"
    return 1
  fi

  if ! verify_gh_asset "$tmpdir" "$tmpdir/$asset" "$version" "$arch" "$asset"; then
    log "ERROR: refusing to install an unverified GitHub CLI"
    return 1
  fi

  if ! tar -xzf "$tmpdir/$asset" -C "$tmpdir"; then
    log "ERROR: could not unpack $asset"
    return 1
  fi

  # The upstream tarball holds one directory named after the asset, with
  # the binary in bin/. The path is spelled out: `find` would match any
  # archive member called "gh" and its traversal order is not guaranteed.
  binary="$tmpdir/gh_${version}_linux_${arch}/bin/gh"
  if [ ! -f "$binary" ]; then
    log "ERROR: $asset does not contain a gh binary"
    return 1
  fi

  # `install` creates the file as its invoking user and runs under sudo, so
  # the result is root-owned with the mode the runner needs. The target
  # directory is not guaranteed to exist on a bare host.
  #
  # A directory that is CREATED here is created with a mode that is not
  # group or other writable: the umask of the host would otherwise hand
  # out a dir that the check below refuses. The mode of a directory that
  # is already there is NOT touched — that dir belongs to the host, not
  # to the provisioning.
  if ! run_privileged mkdir -p -m 0755 "$(dirname "$GH_INSTALL_PATH")"; then
    log "ERROR: could not create $(dirname "$GH_INSTALL_PATH")"
    return 1
  fi
  # The dir that will hold the gh is CHECKED before the binary is staged
  # in it. The check is the only thing between a job and the ability to
  # replace the gh, and it is worth nothing after the fact: a dir that
  # was replaced between the check and the install is exactly the race
  # the check exists to close.
  if ! assert_gh_install_dir_protected; then
    log "ERROR: the GitHub CLI was not installed into a directory that is out of reach"
    return 1
  fi
  # The binary is staged next to the target and moved into place: `install`
  # truncates the destination in place, so replacing a gh that a running
  # job is executing fails with ETXTBSY. A rename(2) within one directory
  # is atomic, so a job sees either the old binary or the new one.
  local staged="${GH_INSTALL_PATH}.new.$$"
  if ! run_privileged install -m 0755 "$binary" "$staged"; then
    log "ERROR: could not install gh to $GH_INSTALL_PATH"
    run_privileged rm -f "$staged" || true
    return 1
  fi
  if ! run_privileged mv -f "$staged" "$GH_INSTALL_PATH"; then
    log "ERROR: could not install gh to $GH_INSTALL_PATH"
    run_privileged rm -f "$staged" || true
    return 1
  fi
}

# The directory that holds the host-wide GitHub CLI.
#
# It is the directory that decides whether the gh can be replaced: the
# write permission on the CONTAINING DIRECTORY is what unlink(2) and
# rename(2) look at, not the owner or the mode of the file inside it.
gh_install_dir() {
  local dir
  dir="$(dirname "$GH_INSTALL_PATH")"
  # The path is canonicalised so that it can be compared with another
  # path: a symlinked /usr/local/bin and the /usr/local it points at
  # are the same directory.
  if [ -d "$dir" ]; then
    (cd "$dir" 2>/dev/null && pwd -P) || printf '%s' "$dir"
  else
    printf '%s' "$dir"
  fi
}

# Whether a directory holds the GitHub CLI, or holds the directory that
# holds it.
#
# A directory that holds the gh must never be writable by the runner
# user: that user could delete the gh and put their own binary in its
# place. A directory that HOLDS the directory that holds the gh counts
# for the same reason — renaming the directory that holds the gh is
# enough.
dir_holds_the_gh() {
  local dir="$1" gh_dir
  [ -n "$dir" ] || return 1
  gh_dir="$(gh_install_dir)"
  if [ "$dir" = "$gh_dir" ]; then
    return 0
  fi
  if [ "${gh_dir#"$dir"/}" != "$gh_dir" ]; then
    return 0
  fi
  return 1
}

# Repair the mode and the owner of an installed gh.
#
# A fresh install gets them from `install -m 0755`. A gh that is already
# there may have been left behind by another job on this shared host with
# a mode that keeps the runner user out — and then every job on the host
# dies with "gh: command not found" while the provisioning reports
# success. The mode is repaired instead of assumed.
#
# The owner is repaired to root:root and NEVER to the user that runs the
# provisioning. /usr/local/bin/gh is a HOST-WIDE binary: every job on
# the host runs it. A gh the runner user owns is a gh that every job —
# and every pull request that runs on this host — can replace with
# something else, and the next job that calls `gh api` then runs the
# attacker's code with its own GITHUB_TOKEN. Handing a host-wide binary
# to the runner user is exactly the privilege the fleet does not grant.
#
# The repair stops at the BINARY. The directory that holds it is not
# repaired: it is checked (see assert_gh_install_dir_protected). Taking
# a directory over is not the provisioning's business — /usr/local/bin
# holds every host-wide binary on the host, and chowning it changes the
# ownership of a directory that belongs to somebody else.
repair_gh_binary() {
  if ! run_privileged chmod 0755 "$GH_INSTALL_PATH"; then
    log "ERROR: could not make $GH_INSTALL_PATH world executable"
    return 1
  fi
  if ! run_privileged chown root:root "$GH_INSTALL_PATH"; then
    log "ERROR: could not set the owner of $GH_INSTALL_PATH to root:root"
    log "ERROR: $GH_INSTALL_PATH is a host-wide binary and must not belong to a job user"
    return 1
  fi
}

# Install the GitHub CLI from the official release tarball.
#
# The GitHub-hosted images ship gh pre-installed; a bare self-hosted host
# does not, so a workflow that calls `gh api` dies with "gh: command not
# found" (exit code 127) while the runner itself looks healthy. The binary
# goes to /usr/local/bin/gh — root-owned, world executable and on the
# default GitHub Actions job PATH — so the non-root runner user can run it.
#
# An already-installed file is kept only when its bytes match the recorded
# binary digest. A version string is not a pin: obtaining one executes the
# file, and a script that prints the right version would then be chowned
# root:root and left in place. A symlink is not the installed binary either
# — sha256sum and chown follow it — so it is replaced, not repaired.
#
# The download is verified against the pinned sha256 before it is unpacked.
# Everything the host runs as root is worth verifying: this binary ends up
# world executable and shared by every job on the fleet.
ensure_gh_linux() {
  local version
  # The release is resolved first: a request for a release that is not
  # pinned is refused before anything else is looked at.
  if ! version="$(gh_version)"; then
    exit 1
  fi

  local arch asset url tmpdir
  # The asset for this host is resolved next: a host that has no gh
  # release for its architecture cannot be provisioned with one at all,
  # and that is worth saying before anything else is tried.
  arch="$(gh_linux_arch)" || {
    log "ERROR: no GitHub CLI asset for this architecture"
    exit 1
  }

  asset="gh_${version}_linux_${arch}.tar.gz"
  url="https://github.com/cli/cli/releases/download/v${version}/${asset}"

  # The install path is checked against the job PATH BEFORE anything is
  # downloaded. A gh outside the PATH a job gets is a gh no job can
  # find, and the check that notices that used to run at the very end —
  # after the release had been downloaded, unpacked and written.
  if ! assert_gh_install_path_on_job_path; then
    exit 1
  fi

  # An existing file is examined only after the directory is known to be
  # out of a job user's reach, and it is never executed. A version string
  # is not a pin. A symlink is not hashed or chowned: both follow it.
  if [ -e "$GH_INSTALL_PATH" ] || [ -L "$GH_INSTALL_PATH" ]; then
    if ! assert_gh_install_dir_protected; then
      exit 1
    fi
    if [ ! -L "$GH_INSTALL_PATH" ] && [ -f "$GH_INSTALL_PATH" ] &&
      gh_file_matches_pin "$version" "$arch"; then
      log "gh already present at $GH_INSTALL_PATH"
      if ! repair_gh_binary; then
        exit 1
      fi
      return
    fi
    log "replacing GitHub CLI at $GH_INSTALL_PATH (the on-disk file is not the pinned binary)"
  else
    log "installing GitHub CLI ${version} (${asset})"
  fi

  # The release has to be pinned, and that is decided BEFORE the
  # download: a release without a recorded digest has no anchor, and the
  # upstream checksum file cannot be one. The next maintainer action,
  # bumping GH_VERSION, must not silently swap the trust anchor for one
  # that arrives from the same origin as the tarball.
  if ! gh_expected_sha256 "$version" "$arch" >/dev/null; then
    log "ERROR: no pinned sha256 for the GitHub CLI ${version} ${arch} asset"
    log "ERROR: add the digest to gh_expected_sha256 for ${version} ${arch}"
    exit 1
  fi

  tmpdir="$(mktemp -d)"
  # The cleanup trap is removed again below. Only the trap this function
  # installed is removed: the one that was in place before is put back, so
  # sourcing this script does not swallow a cleanup the caller registered.
  local previous_exit_trap
  previous_exit_trap="$(trap -p EXIT)"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmpdir'" EXIT
  # The whole install runs in one place and every step of it is checked.
  # A failure in the middle of it — a download that dies, an archive that
  # does not unpack — used to abort the script with `set -e` while THIS
  # trap was still installed, so the caller's trap was lost and the
  # cleanup it registered never ran.
  if ! install_gh_release "$tmpdir" "$version" "$arch" "$asset" "$url"; then
    # The temp dir goes first: a failing `rm` must not leave it behind
    # with no trap left to clean it.
    rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
    # The caller's trap has to be back in place before the script leaves,
    # or the cleanup it registered never runs.
    restore_exit_trap "$previous_exit_trap"
    exit 1
  fi
  rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
  restore_exit_trap "$previous_exit_trap"
  # The repair runs on every path, not only on the one that finds a gh
  # that is already there: the binary that was just installed is the
  # binary every job on the host runs, and it has to be root-owned and
  # world executable whatever the install path was.
  if ! repair_gh_binary; then
    exit 1
  fi
  log "gh $("$GH_INSTALL_PATH" --version | head -1) installed to $GH_INSTALL_PATH"
}

# Install the GitHub CLI on a macOS host.
#
# The pinned release install is Linux-only: the release tarball is built
# for linux, and the Homebrew prefix on macOS is not on the Linux job
# PATH. Homebrew ships the same CLI, so a macOS host gets it from there.
ensure_gh_macos() {
  if command -v gh >/dev/null 2>&1; then
    log "gh $(gh --version | head -1) already present"
    return
  fi
  if ! command -v brew >/dev/null 2>&1; then
    log "WARN: Homebrew not found; skipping the GitHub CLI install"
    return
  fi
  log "installing the GitHub CLI via Homebrew"
  # Homebrew refuses to run as root, so the documented root flow has to
  # install as the tool user.
  as_tool_user brew install gh
}

# The user-local tools are installed for the TOOL USER — the runner
# user — because a job runs as that user. When the provisioning runs as
# root, the tools land in the runner user's home and NOT in /root: a
# tool in a home the job cannot read is a tool the job cannot run.
ensure_uv() {
  resolve_tool_dirs
  if [ -x "$TOOL_HOME/.local/bin/uv" ]; then
    log "uv already present at $TOOL_HOME/.local/bin/uv"
    return
  fi
  log "installing uv via astral.sh (to $TOOL_HOME/.local/bin/uv)"
  as_tool_user bash -c 'curl -fsSL https://astral.sh/uv/install.sh | sh'
}

ensure_bun() {
  resolve_tool_dirs
  if [ -x "$TOOL_HOME/.bun/bin/bun" ]; then
    log "bun already present at $TOOL_HOME/.bun/bin/bun"
    return
  fi
  log "installing bun"
  as_tool_user bash -c 'curl -fsSL https://bun.sh/install | bash'
}

# The reviewed Archgate release for this host. A version without a
# recorded archive digest is refused before anything is downloaded.
archgate_version() {
  if [ -z "$ARCHGATE_VERSION" ]; then
    log_stderr "ERROR: ARCHGATE_VERSION is empty: the Archgate install is pinned"
    log_stderr "ERROR: set ARCHGATE_VERSION to a release recorded in archgate_expected_sha256"
    return 1
  fi
  if [ "$ARCHGATE_VERSION" = "latest" ]; then
    log_stderr "ERROR: ARCHGATE_VERSION=latest is not supported: the Archgate install is pinned"
    log_stderr "ERROR: set ARCHGATE_VERSION to a release recorded in archgate_expected_sha256"
    return 1
  fi
  printf '%s' "${ARCHGATE_VERSION#v}"
}

archgate_platform() {
  case "${uname_s}-${uname_m}" in
    Linux-x86_64 | Linux-amd64) printf 'linux-x64' ;;
    Linux-aarch64 | Linux-arm64) printf 'linux-arm64' ;;
    Darwin-arm64 | Darwin-aarch64) printf 'darwin-arm64' ;;
    *)
      log_stderr "ERROR: unsupported platform '${uname_s}/${uname_m}' for the pinned Archgate install"
      return 1
      ;;
  esac
}

# The download URL of the reviewed release archive. Upstream archgate
# ships no linux/arm64 asset, so that platform uses the org-published
# archive from the r3dlex/superman releases.
archgate_archive_url() {
  local version="$1" platform="$2"
  case "$platform" in
    linux-x64 | darwin-arm64)
      printf 'https://github.com/archgate/cli/releases/download/v%s/archgate-%s.tar.gz' \
        "$version" "$platform"
      ;;
    linux-arm64)
      printf 'https://github.com/%s/releases/download/archgate-v%s-linux-arm64/archgate-linux-arm64.tar.gz' \
        "$SUPERMAN_REPO" "$version"
      ;;
    *)
      return 1
      ;;
  esac
}

# Exact archive sha256 pins from .superman/ci/tool-assets.json (Archgate
# 0.63.0), matching scripts/colima-ci/Dockerfile and the ci-images
# profiles.
archgate_expected_sha256() {
  local version="$1" platform="$2"
  case "${version}-${platform}" in
    0.63.0-darwin-arm64)
      printf '96df56739d237ef80952ea6702d926e2b5462cb98708d7c7689b7057046d1310'
      ;;
    0.63.0-linux-x64)
      printf 'cafbb67308b06df13a03c6e5409026de9694d2092de439613d5946198fad1cd1'
      ;;
    0.63.0-linux-arm64)
      printf 'df4947b90150fe5e19fc6eb636892e61ece6a0af279a485163c09577ae30d08a'
      ;;
    *)
      return 1
      ;;
  esac
}

# Exact extracted-binary sha256 pin for the org-published linux/arm64
# archive (recorded in .superman/ci/tool-assets.json). The upstream
# linux-x64 and darwin-arm64 archives carry no separate binary digest:
# the single-member archive digest anchors the binary bytes.
archgate_binary_sha256() {
  local version="$1" platform="$2"
  case "${version}-${platform}" in
    0.63.0-linux-arm64)
      printf 'a029e324126ae2e2635a50fb6d8715ab1e1d4b6c5f8ec070a77d6d4c080e285d'
      ;;
    *)
      return 1
      ;;
  esac
}

# True when the installed binary already is the pinned release. On
# linux/arm64 that is proven by the recorded binary digest; on the
# upstream platforms the installed binary is trusted to report the
# pinned version (the install path itself is digest-verified).
archgate_file_matches_pin() {
  local version="$1" platform="$2" expected_bin actual out
  [ -f "$ARCHGATE_INSTALL_PATH" ] || return 1
  [ -L "$ARCHGATE_INSTALL_PATH" ] && return 1
  expected_bin="$(archgate_binary_sha256 "$version" "$platform" || true)"
  if [ -n "$expected_bin" ]; then
    actual="$(file_sha256 "$ARCHGATE_INSTALL_PATH")" || return 1
    [ "$actual" = "$expected_bin" ]
    return
  fi
  out="$("$ARCHGATE_INSTALL_PATH" --version 2>/dev/null)" || return 1
  case "$out" in
    *"$version"*) return 0 ;;
    *) return 1 ;;
  esac
}

# Download, verify and install the reviewed Archgate release archive to
# ARCHGATE_INSTALL_PATH: root-owned, mode 0755, staged and renamed so a
# half-written binary is never visible on the job PATH.
install_archgate_release() {
  local tmpdir="$1" version="$2" platform="$3" url="$4"
  local expected_archive expected_binary actual_archive actual_binary binary install_dir staged

  expected_archive="$(archgate_expected_sha256 "$version" "$platform" || true)"
  expected_binary="$(archgate_binary_sha256 "$version" "$platform" || true)"
  if [ -z "$expected_archive" ]; then
    log "ERROR: no pinned archive sha256 for Archgate ${version} ${platform}"
    return 1
  fi
  if ! download_https_file "$url" "$tmpdir/archgate.tar.gz"; then
    log "ERROR: the download of the Archgate ${version} archive failed"
    return 1
  fi
  if ! actual_archive="$(file_sha256 "$tmpdir/archgate.tar.gz")"; then
    log "ERROR: could not compute the sha256 of the Archgate archive"
    return 1
  fi
  if [ "$actual_archive" != "$expected_archive" ]; then
    log "ERROR: sha256 mismatch for the Archgate ${version} archive"
    log "ERROR: expected $expected_archive"
    log "ERROR: got      $actual_archive"
    return 1
  fi
  binary="$tmpdir/archgate"
  if ! extract_tar_gz_entry "$tmpdir/archgate.tar.gz" "archgate" "$binary"; then
    log "ERROR: could not unpack archgate from the release archive"
    return 1
  fi
  if [ -n "$expected_binary" ]; then
    if ! actual_binary="$(file_sha256 "$binary")"; then
      log "ERROR: could not compute the sha256 of the unpacked archgate binary"
      return 1
    fi
    if [ "$actual_binary" != "$expected_binary" ]; then
      log "ERROR: binary sha256 mismatch for archgate (${version} ${platform})"
      log "ERROR: expected $expected_binary"
      log "ERROR: got      $actual_binary"
      return 1
    fi
    log "verified: the Archgate archive matches sha256 $actual_archive and the binary matches sha256 $actual_binary"
  else
    log "verified: the Archgate archive matches sha256 $actual_archive"
  fi

  install_dir="$(dirname "$ARCHGATE_INSTALL_PATH")"
  if ! ensure_install_dir "$install_dir"; then
    log "ERROR: could not create $install_dir"
    return 1
  fi
  if ! assert_install_dir_protected "$install_dir" "$ARCHGATE_INSTALL_PATH"; then
    if [ "${USER_MODE:-0}" = "1" ]; then
      log "ERROR: Archgate was not installed into a user-protected directory"
    else
      log "ERROR: Archgate was not installed into a root-protected directory"
    fi
    return 1
  fi
  staged="${ARCHGATE_INSTALL_PATH}.new.$$"
  if ! run_install_write install -m 0755 "$binary" "$staged"; then
    log "ERROR: could not stage archgate to $staged"
    run_install_write rm -f "$staged" || true
    return 1
  fi
  if ! run_install_write mv -f "$staged" "$ARCHGATE_INSTALL_PATH"; then
    log "ERROR: could not install archgate to $ARCHGATE_INSTALL_PATH"
    run_install_write rm -f "$staged" || true
    return 1
  fi
}

# Install the reviewed, SHA-256-verified Archgate release binary at
# /usr/local/bin/archgate (root-owned, 0755, on the default job PATH) — or
# in the selected user-owned prefix on macOS --user-mode — so
# `superman doctor` and the ARCHGATE_BIN-asserting gate suites find it.
# A legacy user-local ~/.archgate/bin/archgate from the pre-pin
# provisioning is left in place (never deleted), but ARCHGATE_BIN always
# names the reviewed binary.
ensure_archgate() {
  local version platform url tmpdir previous_exit_trap
  if ! version="$(archgate_version)"; then
    exit 1
  fi
  if ! platform="$(archgate_platform)"; then
    exit 1
  fi
  if ! archgate_expected_sha256 "$version" "$platform" >/dev/null; then
    log "ERROR: no pinned archive sha256 for Archgate ${version} ${platform}"
    log "ERROR: record the digest from .superman/ci/tool-assets.json"
    exit 1
  fi
  if ! assert_host_install_path_on_job_path "$ARCHGATE_INSTALL_PATH" "archgate"; then
    exit 1
  fi

  if [ -e "$ARCHGATE_INSTALL_PATH" ] || [ -L "$ARCHGATE_INSTALL_PATH" ]; then
    if ! assert_install_dir_protected "$(dirname "$ARCHGATE_INSTALL_PATH")" "$ARCHGATE_INSTALL_PATH"; then
      exit 1
    fi
    if [ ! -L "$ARCHGATE_INSTALL_PATH" ] && archgate_file_matches_pin "$version" "$platform"; then
      log "archgate ${version} already present at $ARCHGATE_INSTALL_PATH"
      if ! repair_host_binary "$ARCHGATE_INSTALL_PATH"; then
        exit 1
      fi
      return
    fi
    log "replacing archgate at $ARCHGATE_INSTALL_PATH (the on-disk file is not the pinned binary)"
  else
    log "installing archgate ${version} (${platform}) to $ARCHGATE_INSTALL_PATH"
  fi

  url="$(archgate_archive_url "$version" "$platform")"
  tmpdir="$(mktemp -d)"
  previous_exit_trap="$(trap -p EXIT)"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmpdir'" EXIT
  if ! install_archgate_release "$tmpdir" "$version" "$platform" "$url"; then
    rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
    restore_exit_trap "$previous_exit_trap"
    exit 1
  fi
  rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
  restore_exit_trap "$previous_exit_trap"
  if ! repair_host_binary "$ARCHGATE_INSTALL_PATH"; then
    exit 1
  fi
  log "archgate installed to $ARCHGATE_INSTALL_PATH"
}

# Quote an argument for a shell command string.
quote_for_shell() {
  printf "'%s'" "${1//\'/\'\\\'\'}"
}

# Run a command as another user.
#
# Becoming another user needs privilege, and how that privilege is
# obtained depends on who runs the script:
#
#   - Root needs NO escalation command at all: setpriv, runuser and su
#     can all drop to another account. They are tried in that order and
#     sudo comes last — a root host does not always have sudo
#     installed, and requiring it would fail a perfectly good host over
#     a missing helper.
#   - Any other user can only reach another account through a real
#     sudo.
#
# A pinned escalation command that is not a sudo cannot switch users at
# all: it runs the command as the INVOKING user. For the check that
# verifies the runner user that is the worst possible outcome — root
# bypasses the mode bits, so the check would pass for a binary the
# runner user cannot execute. That case is refused with exit code 2
# instead of quietly running the command as the wrong user.
#
# Without sudo, the command runs under a CLEAN environment that
# presents the target user's identity, the way sudo's env_reset does:
# see the comment in the root branch below.
#
# Exit codes: 0 the command ran, 1 it ran and failed, 2 the user could
# not be switched to at all.
as_user() {
  local user="$1"
  shift
  local invoking
  invoking="$(id -un)"
  if [ "$invoking" = "$user" ]; then
    "$@"
    return
  fi
  if [ "${USER_MODE:-0}" = "1" ]; then
    log "ERROR: --user-mode runs without sudo and cannot switch from $invoking to $user"
    return 2
  fi

  if [ "$(id -u)" -eq 0 ]; then
    # A pinned escalation command is honoured even for root: an operator
    # who set $PROVISION_SUDO expects it to be the way the script
    # reaches another account. The default is empty on a root host —
    # root needs no escalation — and a command that is not a sudo
    # cannot switch users at all, so only a real sudo is used here.
    if [ -n "$PROVISION_SUDO" ] && is_sudo "$PROVISION_SUDO"; then
      if [ "$NON_INTERACTIVE" = "1" ]; then
        "$PROVISION_SUDO" -n -u "$user" -- "$@"
      else
        "$PROVISION_SUDO" -u "$user" -- "$@"
      fi
      return $?
    fi
    # Root needs NO escalation command at all: setpriv, runuser and su
    # can all drop to another account. They are tried in that order and
    # sudo comes last — a root host does not always have sudo
    # installed, and requiring it would fail a perfectly good host over
    # a missing helper.
    #
    # A failed SWITCH is reported as 2 and not as the status of the
    # command: the command never ran, so its status says nothing about
    # what happened, and the caller has to be able to tell the two
    # apart.
    #
    # The probe that tells the two apart runs `env` and not `true`:
    # `true` is a shell builtin, and a switch helper EXECs the command
    # it was given, so a builtin is not something it can run.
    #
    # None of these helpers gives the command the environment sudo
    # does. setpriv changes the uid and keeps the WHOLE invoking
    # environment, HOME included — root's, when provisioning runs as
    # root — and `gh` then dies on /root/.config with Permission denied.
    # runuser -u and su (without -) do set HOME and SHELL (plus USER and
    # LOGNAME for a non-root target), but they keep everything else, and
    # `gh` resolves its config dir from GH_CONFIG_DIR and
    # XDG_CONFIG_HOME BEFORE it looks at HOME: an invoker that has
    # either pointing under /root breaks the check the same way.
    #
    # The command is therefore run, under all three helpers alike, by
    # `env -i` with an allowlist — what sudo's env_reset keeps: PATH (the
    # callers rely on it, and pass their own `env PATH=...` when they
    # need a different one; an inner env wins), USER and LOGNAME, HOME
    # from the passwd entry, SHELL where getent can read it (not on
    # macOS), and the locale and terminal variables that are set. When
    # the passwd entry has no home, HOME is left out.
    #
    # The proxy and CA settings are kept as well: the tool installs
    # (uv, bun, archgate, npm, brew) run through here and download over
    # HTTPS, and a host behind a proxy or a private CA cannot provision
    # without them. They carry no identity and gh does not read its
    # config dir from any of them.
    #
    # The command also starts in a directory the target user can reach:
    # its home, else /. setpriv keeps the invoker's working directory
    # (/root, typically), and an unset or unusable HOME does NOT make
    # programs fall back to passwd — Go's os.UserHomeDir() reads $HOME
    # and nothing else, and go-gh then uses a RELATIVE .config/gh under
    # the working directory. The callers pass absolute paths, so the
    # change of directory is invisible to them.
    local home="" shell="" dir="/" name
    local -a clean=(env -i "PATH=${PATH:-/usr/bin:/bin}" "USER=$user" "LOGNAME=$user")
    if home="$(user_home "$user")"; then
      clean+=("HOME=$home")
      case "$home" in
        /*) dir="$home" ;;
      esac
    fi
    if shell="$(user_shell "$user")"; then
      clean+=("SHELL=$shell")
    fi
    for name in LANG TERM "${!LC_@}" \
      http_proxy https_proxy no_proxy all_proxy \
      HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY \
      SSL_CERT_FILE SSL_CERT_DIR CURL_CA_BUNDLE REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS; do
      if [ -n "${!name+x}" ]; then
        clean+=("$name=${!name}")
      fi
    done
    # shellcheck disable=SC2016
    local -a run=("${clean[@]}" /bin/sh -c 'cd "$1" 2>/dev/null || cd /; shift; exec "$@"' sh "$dir" "$@")
    local status=0
    if command -v setpriv >/dev/null 2>&1; then
      setpriv --reuid="$user" --regid="$(id -g "$user")" --init-groups -- "${run[@]}" || status=$?
      if [ "$status" != "0" ] &&
        ! setpriv --reuid="$user" --regid="$(id -g "$user")" --init-groups -- env >/dev/null 2>&1; then
        log "ERROR: could not switch to $user"
        return 2
      fi
      return "$status"
    fi
    if command -v runuser >/dev/null 2>&1; then
      runuser -u "$user" -- "${run[@]}" || status=$?
      if [ "$status" != "0" ] && ! runuser -u "$user" -- env >/dev/null 2>&1; then
        log "ERROR: could not switch to $user"
        return 2
      fi
      return "$status"
    fi
    if command -v su >/dev/null 2>&1; then
      # su takes the command as ONE string, so the arguments are quoted
      # into it.
      local quoted="" arg
      for arg in "${run[@]}"; do
        quoted="$quoted $(quote_for_shell "$arg")"
      done
      su -s /bin/sh -c "exec$quoted" "$user" || status=$?
      if [ "$status" != "0" ] && ! su -s /bin/sh -c "exec env" "$user" >/dev/null 2>&1; then
        log "ERROR: could not switch to $user"
        return 2
      fi
      return "$status"
    fi
  fi

  local escalate="$PROVISION_SUDO"
  if [ -z "$escalate" ]; then
    escalate="sudo"
  fi
  if ! is_sudo "$escalate"; then
    log "ERROR: cannot run a command as $user"
    log "ERROR: '$escalate' is not a sudo and cannot switch users; the command would run as $invoking"
    return 2
  fi
  if [ "$NON_INTERACTIVE" = "1" ]; then
    "$escalate" -n -u "$user" -- "$@"
  else
    "$escalate" -u "$user" -- "$@"
  fi
}

# Run a command as the user the user-local tools belong to, with that
# user's home and the tool bin dirs on the PATH.
as_tool_user() {
  resolve_tool_dirs
  if [ "$TOOL_USER" = "$(id -un)" ]; then
    env HOME="$TOOL_HOME" PATH="$TOOL_PATH:$PATH" "$@"
    return
  fi
  as_user "$TOOL_USER" env HOME="$TOOL_HOME" PATH="$TOOL_PATH:$PATH" "$@"
}

# A temp dir the TOOL USER can write to.
#
# The installs that run as the tool user need a directory they own:
# mktemp -d makes one owned by the invoking user, and a root-owned 0700
# temp dir cannot be cloned into by the runner user.
tool_tmpdir() {
  local dir
  dir="$(mktemp -d)" || return 1
  if [ "$TOOL_USER" != "$(id -un)" ]; then
    if ! run_privileged chown "$TOOL_USER" "$dir"; then
      rm -rf "$dir"
      return 1
    fi
  fi
  printf '%s' "$dir"
}

# The runner homes on this host, one per line.
#
# The RUNNER_HOMES knob names them with absolute paths. The glob under
# $HOME is the macOS layout. The home-parent scan is the Linux fleet
# layout: a root-run provision has HOME=/root, and the runners live one
# level below /home. An explicitly empty RUNNER_HOME_PARENTS scans nothing.
#
# A knob entry that is NOT absolute is resolved against the current
# working directory, the way the other two scripts in this repository
# resolve it: the provisioning switches users, and the switched command
# starts in the TARGET's home, so a relative path would name a different
# file there than it names here. Resolving it once, here, means every
# consumer of the list sees the same path.
#
# Both halves of the script use this list, so the runner home that is
# verified is the runner home whose .path file is written.
runner_home_dirs() {
  local dir parent seen=""
  local -a knob_dirs=()

  emit_runner_dir() {
    local candidate="$1" key
    [ -n "$candidate" ] || return 0
    while [ "$candidate" != "/" ]; do
      case "$candidate" in
        */) candidate="${candidate%/}" ;;
        */.)
          candidate="${candidate%/.}"
          [ -n "$candidate" ] || candidate="/"
          ;;
        *) break ;;
      esac
    done
    while :; do
      case "$candidate" in
        ./*)
          candidate="${candidate#./}"
          while :; do
            case "$candidate" in
              /*) candidate="${candidate#/}" ;;
              *) break ;;
            esac
          done
          ;;
        *) break ;;
      esac
    done
    if [ "$candidate" = "." ]; then
      candidate="$PWD"
    fi
    case "$candidate" in
      /*) ;;
      *) candidate="${PWD%/}/$candidate" ;;
    esac
    [ -d "$candidate" ] || return 0
    if ! key="$(cd -- "$candidate" 2>/dev/null && pwd -P)"; then
      key="$candidate"
    fi
    case "$seen" in
      *"|$key|"*) return 0 ;;
    esac
    seen="$seen|$key|"
    printf '%s\n' "$candidate"
  }

  if [ -n "${RUNNER_HOMES:-}" ]; then
    read -r -a knob_dirs <<<"$RUNNER_HOMES" || true
  fi
  for dir in "${knob_dirs[@]:-}"; do
    emit_runner_dir "$dir"
  done
  for dir in "$HOME"/actions-runner*; do
    if [ "${USER_MODE:-0}" = "1" ] && [ -d "$dir" ]; then
      local home_scanned_owner
      home_scanned_owner="$(dir_owner "$dir")"
      [ "$home_scanned_owner" = "$(id -un)" ] || continue
    fi
    emit_runner_dir "$dir"
  done
  while IFS= read -r parent; do
    [ -n "$parent" ] || continue
    for dir in "$parent"/*/actions-runner*; do
      if [ "${USER_MODE:-0}" = "1" ] && [ -d "$dir" ]; then
        local scanned_owner
        scanned_owner="$(dir_owner "$dir")"
        [ "$scanned_owner" = "$(id -un)" ] || continue
      fi
      emit_runner_dir "$dir"
    done
  done < <(home_parents)
  unset -f emit_runner_dir
}

# The owners of the runner homes on this host, one per line.
#
# Every existing home is looked at: two runner homes on one host can
# belong to different users, and verifying only the first one would
# leave the second unchecked.
runner_home_owners() {
  local runner_dir owner
  while IFS= read -r runner_dir; do
    [ -n "$runner_dir" ] || continue
    owner="$(stat -c '%U' "$runner_dir" 2>/dev/null || true)"
    if [ -z "$owner" ]; then
      owner="$(stat -f '%Su' "$runner_dir" 2>/dev/null || true)"
    fi
    # An id with no passwd entry comes back as UNKNOWN; that is not a user
    # to run a job as.
    if [ -n "$owner" ] && [ "$owner" != "UNKNOWN" ]; then
      printf '%s\n' "$owner"
    fi
  done < <(runner_home_dirs)
}

# The user the runner service runs as. It is the owner of the runner home
# — never hardcoded, the same way install-disk-cleanup.sh does it — and
# never derived from $HOME either: provisioning runs as root, and root's
# home holds no runner directory, so a $HOME-based lookup always fell
# back to root and the "the runner user can run gh" check verified root
# instead of the user a job actually runs as.
#
# A runner home owned by root is NOT a runner user: root bypasses the
# mode bits, so a check that ran as root would pass for a binary the
# runner user cannot execute. Such a home is skipped here, and the check
# that uses the owner skips it too — it falls back to the
# world-executable proof when no other runner home is left.
runner_user() {
  local owner
  while IFS= read -r owner; do
    [ -n "$owner" ] || continue
    [ "$(id -u "$owner" 2>/dev/null || true)" = "0" ] && continue
    printf '%s' "$owner"
    return 0
  done < <(runner_home_owners)
  return 1
}

# The passwd entry of a user, from getent, one line.
#
# The name is handed to getent as an argument, never to a shell, so any
# name the database holds is accepted — `user@domain` from SSSD
# included. getent resolves a numeric key as a uid, so the entry has to
# NAME the user that was asked for. Fails when there is no getent
# (macOS) or no entry.
passwd_entry() {
  local user="$1" entry=""
  case "$user" in
    "" | - | +) return 1 ;;
  esac
  command -v getent >/dev/null 2>&1 || return 1
  entry="$(getent passwd -- "$user" 2>/dev/null)" || return 1
  entry="${entry%%$'\n'*}"
  [ "${entry%%:*}" = "$user" ] || return 1
  printf '%s' "$entry"
}

# One field of the passwd entry of a user (1-based: 6 is the home, 7
# the login shell). Fails when there is no entry; a field the entry
# leaves empty prints nothing.
passwd_field() {
  local entry
  local -a fields
  entry="$(passwd_entry "$1")" || return 1
  IFS=: read -r -a fields <<<"$entry"
  printf '%s' "${fields[$(($2 - 1))]:-}"
}

# The login shell of a user, from the passwd database. Only getent can
# tell; without it the shell is unknown and the caller leaves it out.
user_shell() {
  local shell
  shell="$(passwd_field "$1" 7)" || return 1
  [ -n "$shell" ] || return 1
  printf '%s' "$shell"
}

# The home directory of a user, from the passwd database.
#
# getent is asked first: it takes any name the database holds. An entry
# it finds with an empty home field genuinely has no home, and that is
# a failure. Without getent (macOS) or without an entry, the shell
# expands ~user through the same database — that path evaluates the
# name, so only the characters a portable passwd name holds are let
# through it. An unknown user leaves the tilde unexpanded, which is how
# the failure is detected.
user_home() {
  local user="$1" home=""
  if home="$(passwd_field "$user" 6)"; then
    [ -n "$home" ] || return 1
    printf '%s' "$home"
    return 0
  fi
  # A user name is a passwd entry, not a shell fragment: only the
  # characters a passwd name can hold are accepted.
  case "$user" in
    "" | - | + | *[!A-Za-z0-9._-]*) return 1 ;;
  esac
  home="$(eval "printf '%s' ~${user}" 2>/dev/null || true)"
  case "$home" in
    "" | "~" | "~"*) return 1 ;;
  esac
  printf '%s' "$home"
}

# Whether a file can be executed by EVERY user on the host. The "other"
# execute bit is what says that: the owner and the group bits say
# nothing about the other users.
world_executable() {
  local file="$1" mode other
  mode="$(path_mode "$file")"
  [ -n "$mode" ] || return 1
  other="${mode: -1}"
  case "$other" in
    1 | 3 | 5 | 7) return 0 ;;
    *) return 1 ;;
  esac
}

# The mode of a path, in octal. GNU stat prints it with -c, BSD stat
# with -f; the last three digits are the permission bits.
path_mode() {
  local mode
  mode="$(stat -c '%a' "$1" 2>/dev/null || true)"
  if [ -z "$mode" ]; then
    mode="$(stat -f '%Lp' "$1" 2>/dev/null || true)"
  fi
  printf '%s' "$mode"
}

# The user that owns a path.
path_owner() {
  local owner
  owner="$(stat -c '%U' "$1" 2>/dev/null || true)"
  if [ -z "$owner" ]; then
    owner="$(stat -f '%Su' "$1" 2>/dev/null || true)"
  fi
  printf '%s' "$owner"
}

# Assert that the runner user cannot REPLACE the GitHub CLI.
#
# The binary is root-owned and world executable, and that is not enough:
# unlink(2) and rename(2) are governed by the write permission on the
# CONTAINING DIRECTORY, not by the owner or the mode of the file inside
# it. A root-owned /usr/local/bin/gh inside a runner-owned /usr/local/bin
# can be deleted and replaced by the runner user — and the runner user
# is the identity that executes whatever a pull request asks for — so
# the next job that calls `gh api` runs the attacker's code with the
# job's own GITHUB_TOKEN.
#
# The invariant is therefore about the DIRECTORY that holds the gh:
#   - it belongs to root, and
#   - it is not group or other writable.
#
# Together those two say that only root may replace the gh: the owner
# of the dir is the only account that may write it, and root is that
# account. The check does not have to know which user the jobs run as —
# a dir that only root can write is out of reach of every other account
# on the host, the runner user included.
#
# The check reads the mode and the owner of that directory instead of
# trying a write as the runner user: a write only answers the question
# for the user the script can become, and the whole point is the users
# it CANNOT become.
assert_gh_install_dir_protected() {
  local dir mode owner group_bit other_bit
  dir="$(gh_install_dir)"
  mode="$(path_mode "$dir")"
  if [ -z "$mode" ]; then
    log "ERROR: could not read the mode of $dir"
    log "ERROR: the directory that holds $GH_INSTALL_PATH could not be checked"
    return 1
  fi
  mode="${mode: -3}"

  # The group and the other bits: a dir that a group or every user on
  # the host can write is a dir the gh can be replaced in, no matter who
  # the runner user is.
  group_bit="${mode:1:1}"
  other_bit="${mode:2:1}"
  case "$group_bit" in
    2 | 3 | 6 | 7)
      log "ERROR: $dir is group writable"
      log "ERROR: a member of the group could replace $GH_INSTALL_PATH"
      return 1
      ;;
  esac
  case "$other_bit" in
    2 | 3 | 6 | 7)
      log "ERROR: $dir is writable by every user on this host"
      log "ERROR: any of them could replace $GH_INSTALL_PATH"
      return 1
      ;;
  esac

  # The owner: the dir has to belong to root. A dir that belongs to
  # somebody else is a dir that somebody else can write in — the owner
  # of a directory always can — and that somebody is a job user on this
  # host.
  owner="$(path_owner "$dir")"
  if [ "$owner" != "root" ]; then
    log "ERROR: $dir is not owned by root"
    log "ERROR: only root may replace $GH_INSTALL_PATH"
    log "ERROR: point GH_INSTALL_PATH at a directory that belongs to root, or hand this one over to root by hand"
    return 1
  fi

  log "verified: $dir is owned by root and is not writable by anyone but root"
}

# Assert that the directory that holds the gh is on the PATH a job gets.
#
# A gh outside that PATH is a gh no job can find: the jobs die with
# "gh: command not found" (exit code 127) while the runner itself looks
# healthy. The check runs BEFORE the download, so a host that is pointed
# at the wrong path fails immediately instead of after a release has been
# fetched, unpacked and written.
assert_gh_install_path_on_job_path() {
  local gh_dir
  gh_dir="$(dirname "$GH_INSTALL_PATH")"
  case ":${DEFAULT_JOB_PATH}:" in
    *":${gh_dir}:"*) return 0 ;;
  esac
  log "ERROR: $gh_dir is not on the default job PATH"
  log "ERROR: jobs that call 'gh api' would fail with 'gh: command not found'"
  log "ERROR: the default job PATH is $DEFAULT_JOB_PATH"
  return 1
}

# Assert that the runner user can really run gh. The binary is root-owned
# and world executable by construction, but the job still dies with "gh:
# command not found" when the PATH that carries it is not the one the job
# gets — so the check runs the installed binary under the default job
# PATH, as the runner user.
#
# The check runs as that user and not as root: root bypasses the mode
# bits, so a root-only check would pass for a binary the runner user
# cannot execute.
verify_gh_runnable() {
  if [ "$uname_s" != "Linux" ]; then
    verify_gh_runnable_macos
    return
  fi
  # The gh has to be on the PATH a job gets, and the gh that PATH
  # resolves has to be the one this script installed: an older gh
  # somewhere else on the PATH says nothing about the install — and the
  # job would run that other one.
  if ! assert_gh_install_path_on_job_path; then
    exit 1
  fi
  local job_gh
  if ! job_gh="$(job_path_gh)"; then
    log "ERROR: no gh on the default job PATH"
    log "ERROR: jobs that call 'gh api' would fail with 'gh: command not found'"
    exit 1
  fi
  if [ "$job_gh" != "$GH_INSTALL_PATH" ]; then
    log "ERROR: the default job PATH resolves gh to $job_gh, not to $GH_INSTALL_PATH"
    log "ERROR: jobs that call 'gh api' would run a different GitHub CLI"
    exit 1
  fi

  local owners user status checked=0
  owners="$(runner_home_owners)"
  while IFS= read -r user; do
    [ -n "$user" ] || continue
    if [ "$(id -u "$user" 2>/dev/null || true)" = "0" ]; then
      # A runner home owned by root is NOT a runner user: root bypasses
      # the mode bits, so a check that runs as root passes for a binary
      # the runner user cannot execute. The home is skipped here, the
      # same way runner_user skips it — the two have to agree, or one
      # of them says the host has a runner user and the other says it
      # does not.
      log "WARN: a runner home is owned by root ($user) — that home was skipped"
      continue
    fi
    checked=1
    # The gh is run BY NAME under the job PATH, not by its absolute
    # path: what the jobs do is `gh api`, and the name has to resolve on
    # the PATH they get. Running the absolute path would prove that the
    # file is executable and nothing about the PATH.
    if as_user "$user" env PATH="$DEFAULT_JOB_PATH" gh --version >/dev/null 2>&1; then
      log "verified: $user can run gh on the default job PATH"
    else
      status=$?
      if [ "$status" = "2" ]; then
        log "ERROR: could not verify that $user can run gh"
        log "ERROR: the check could not run as $user, so nothing was verified"
      else
        log "ERROR: $user cannot run gh"
        log "ERROR: jobs that call 'gh api' would fail with 'gh: command not found'"
      fi
      exit 1
    fi
  done <<<"$owners"

  if [ "$checked" = "0" ]; then
    # No runner home on this host — or only one that belongs to root:
    # the runner user cannot be determined, so the check cannot run as
    # that user. That is NOT a reason to fail a host that was just
    # provisioned — a host that is provisioned before the runner is
    # installed is a normal thing to be.
    #
    # The property is PROVEN the other way round instead of skipped: the
    # gh has to be executable by EVERY user on the host, because every
    # job on the host runs it, and the dir that holds it has to be
    # traversable by every user. Both are facts about the mode, and
    # together with the job PATH they say what the check for the runner
    # user would have said.
    log "no runner home found — the runner user check did not run"
    log "the install is verified for every user on this host instead"
    log "set RUNNER_HOMES to the runner home(s) on this host to have it verified as that user"
    if [ ! -x "$GH_INSTALL_PATH" ]; then
      log "ERROR: $GH_INSTALL_PATH is not there"
      exit 1
    fi
    verify_gh_for_every_user "$GH_INSTALL_PATH"
  fi
}

# The gh on the default job PATH, if there is one. A tarball install
# puts it in /usr/local/bin, and that dir is on every job's PATH.
job_path_gh() {
  local dir
  local IFS=:
  for dir in $DEFAULT_JOB_PATH; do
    if [ -x "$dir/gh" ]; then
      printf '%s' "$dir/gh"
      return 0
    fi
  done
  return 1
}

# Assert that the macOS jobs can find the GitHub CLI.
#
# On macOS the pinned release install is Linux-only: gh comes from
# Homebrew, and the Homebrew prefix is not on the default job PATH.
# The prefix is added to the runner's .path file, and this check says
# out loud whether the binary is there — a macOS host that reports
# success without a gh the job can run is the exact failure this check
# exists for.
# True when every runner home's .path file lists the Homebrew prefix.
# No runner home is not a failure: there is no file to check.
macos_prefix_is_on_runner_path() {
  local prefix="$1" runner_dir path_file saw=0
  while IFS= read -r runner_dir; do
    [ -n "$runner_dir" ] || continue
    saw=1
    path_file="$runner_dir/.path"
    if [ ! -f "$path_file" ] || ! path_file_has "$path_file" "$prefix/bin"; then
      log "ERROR: $prefix/bin is not in ${path_file:-the runner .path file}"
      log "ERROR: the runner service builds the job PATH from that file"
      return 1
    fi
  done < <(runner_home_dirs)
  if [ "$saw" -eq 0 ]; then
    return 0
  fi
  return 0
}

verify_gh_runnable_macos() {
  local prefix gh_path job_gh
  prefix="$(homebrew_prefix || true)"
  if [ -n "$prefix" ]; then
    gh_path="$prefix/bin/gh"
    if [ -x "$gh_path" ]; then
      resolve_tool_dirs
      case ":${TOOL_PATH}:" in
        *":${prefix}/bin:"*)
          # TOOL_PATH is filled by resolve_tool_dirs even when no .path
          # file was written. The jobs read the file, not this variable.
          if ! macos_prefix_is_on_runner_path "$prefix"; then
            exit 1
          fi
          log "verified: the GitHub CLI is at $gh_path and $prefix/bin is on the runner PATH"
          verify_gh_runs_as_the_runner_user "$gh_path"
          return
          ;;
      esac
    fi
  fi
  # The gh does not have to come from Homebrew: a gh on the default job
  # PATH is found by every job on the host, Homebrew or not.
  if job_gh="$(job_path_gh)"; then
    log "verified: the GitHub CLI is at $job_gh, on the default job PATH"
    # The same check as the Homebrew branch: the gh has to run as the
    # runner user, because that is the user the jobs run as. With no
    # runner user on the host the property is proved for every user
    # instead.
    verify_gh_runs_as_the_runner_user "$job_gh"
    return
  fi
  log "ERROR: no GitHub CLI found — not in the Homebrew prefix and not on the default job PATH"
  log "ERROR: jobs that call 'gh api' would fail with 'gh: command not found'"
  exit 1
}

# Run the GitHub CLI as the runner user and say out loud what happened.
#
# A gh the runner user cannot execute dies in every job with "gh:
# command not found" while the provisioning reports success, so the
# check runs the binary as that user.
#
# The check CANNOT always run as that user, and then it fails: a host
# without a way to switch accounts has not verified anything, and
# reporting success for an unverified install is the failure this
# check exists for.
#
# A host with NO runner user is a different case: the host was
# provisioned before its runner was installed, which is a normal thing
# to be. The property is proved the other way round instead of skipped
# — the gh has to be executable by every user on the host, because
# every job on the host runs it, and the dir that holds it has to be
# traversable by every user. Both are facts about the mode, and they
# say what the check for the runner user would have said.
verify_gh_runs_as_the_runner_user() {
  local gh_path="$1" runner status=0
  runner="$(runner_user || true)"
  if [ -z "$runner" ]; then
    log "no runner home found — the runner user check did not run"
    log "the install is verified for every user on this host instead"
    log "set RUNNER_HOMES to the runner home(s) on this host to have it verified as that user"
    verify_gh_for_every_user "$gh_path"
    return
  fi
  # The status is captured here and not after the if: the status of an
  # if statement is the status of the branch that ran, and a condition
  # that is false leaves it at zero.
  as_user "$runner" "$gh_path" --version >/dev/null 2>&1 || status=$?
  if [ "$status" = "0" ]; then
    log "verified: $runner can run the GitHub CLI at $gh_path"
    return
  fi
  if [ "$status" = "2" ]; then
    log "ERROR: could not verify that $runner can run $gh_path — the check could not run as $runner"
    log "ERROR: run the provisioning as root, or as a user that can become $runner"
    exit 1
  fi
  log "ERROR: $runner cannot run the GitHub CLI at $gh_path"
  log "ERROR: jobs that call 'gh api' would fail with 'gh: command not found'"
  exit 1
}

# Assert that EVERY user on the host can run the gh.
#
# Every job on the host runs the GitHub CLI, so a gh that only root can
# run is a gh that no job can run. The proof is the mode: the binary
# has to carry the execute bit for "other", and the dir that holds it
# has to be traversable by everybody. Both are facts about the mode, so
# the check does not have to know which user the jobs run as.
verify_gh_for_every_user() {
  local gh_path="$1" gh_dir
  gh_dir="$(dirname "$gh_path")"
  if ! world_executable "$gh_path"; then
    log "ERROR: $gh_path is not executable by every user on this host"
    log "ERROR: jobs that call 'gh api' would fail with 'gh: command not found'"
    exit 1
  fi
  if ! world_executable "$gh_dir"; then
    log "ERROR: $gh_dir is not traversable by every user on this host"
    log "ERROR: jobs that call 'gh api' would fail with 'gh: command not found'"
    exit 1
  fi
  log "verified: $gh_path is executable by every user on this host"
}

# Root owner:group specification across Linux (root:root) and Darwin
# (root:wheel). When `id -gn root` cannot resolve, root:root is used.
root_owner_spec() {
  local grp
  grp="$(id -gn root 2>/dev/null || true)"
  if [ -z "$grp" ]; then
    grp="root"
  fi
  printf 'root:%s' "$grp"
}

# Canonical directory containing a target binary or tree path.
canonical_parent_dir() {
  local target="$1" dir
  dir="$(dirname "$target")"
  if [ -d "$dir" ]; then
    (cd "$dir" 2>/dev/null && pwd -P) || printf '%s' "$dir"
  else
    printf '%s' "$dir"
  fi
}

# True when $1 equals or contains the directory holding $2.
dir_holds_host_binary() {
  local dir="$1" target="$2" target_dir
  [ -n "$dir" ] || return 1
  [ -n "$target" ] || return 1
  if [ -d "$dir" ]; then
    dir="$( (cd "$dir" 2>/dev/null && pwd -P) || printf '%s' "$dir" )"
  fi
  target_dir="$(canonical_parent_dir "$target")"
  if [ "$dir" = "$target_dir" ]; then
    return 0
  fi
  if [ "${target_dir#"$dir"/}" != "$target_dir" ]; then
    return 0
  fi
  return 1
}

# Assert that a directory holding a host-wide tool belongs to root and is
# neither group nor world writable, so pull-request code running as the
# runner user cannot unlink or replace the binary. Symlinked target
# directories are refused before canonicalization so an attacker-controlled
# symlink cannot redirect the check or the staged install.
assert_dir_root_protected() {
  local raw_dir="$1" label="$2" dir mode owner group_bit other_bit
  if [ -L "$raw_dir" ]; then
    log "ERROR: $raw_dir is a symlink; refusing to install $label through a symlinked directory"
    return 1
  fi
  if [ -d "$raw_dir" ]; then
    dir="$( (cd "$raw_dir" 2>/dev/null && pwd -P) || printf '%s' "$raw_dir" )"
  else
    dir="$raw_dir"
  fi
  mode="$(path_mode "$dir")"
  if [ -z "$mode" ]; then
    log "ERROR: could not read the mode of $dir"
    log "ERROR: the directory that holds $label could not be checked"
    return 1
  fi
  mode="${mode: -3}"
  group_bit="${mode:1:1}"
  other_bit="${mode:2:1}"
  case "$group_bit" in
    2 | 3 | 6 | 7)
      log "ERROR: $dir is group writable"
      log "ERROR: a member of the group could replace $label"
      return 1
      ;;
  esac
  case "$other_bit" in
    2 | 3 | 6 | 7)
      log "ERROR: $dir is writable by every user on this host"
      log "ERROR: any of them could replace $label"
      return 1
      ;;
  esac
  owner="$(path_owner "$dir")"
  if [ "$owner" != "root" ]; then
    log "ERROR: $dir is not owned by root"
    log "ERROR: only root may replace $label"
    return 1
  fi
  log "verified: $dir is owned by root and is not writable by anyone but root"
}

# True when a directory exists (not a symlink), is not world-writable, is
# writable by the current user, and is owned by the current user or a non-root
# runner user. Used by --user-mode to decide whether Homebrew's /opt/homebrew
# prefix is usable without sudo before falling back to ~/.local.
user_mode_dir_usable() {
  local raw_dir="$1" dir mode other_bit owner invoking r_owner
  [ ! -L "$raw_dir" ] && [ -d "$raw_dir" ] && [ -w "$raw_dir" ] || return 1
  dir="$( (cd "$raw_dir" 2>/dev/null && pwd -P) || printf '%s' "$raw_dir" )"
  mode="$(path_mode "$dir")"
  [ -n "$mode" ] || return 1
  mode="${mode: -3}"
  other_bit="${mode:2:1}"
  case "$other_bit" in
    2 | 3 | 6 | 7) return 1 ;;
  esac
  owner="$(path_owner "$dir")"
  invoking="$(id -un)"
  if [ -n "$owner" ] && [ "$owner" = "$invoking" ]; then
    return 0
  fi
  while IFS= read -r r_owner; do
    [ -n "$r_owner" ] || continue
    [ "$(id -u "$r_owner" 2>/dev/null || true)" = "0" ] && continue
    if [ "$owner" = "$r_owner" ]; then
      return 0
    fi
  done < <(runner_home_owners)
  return 1
}

# Select the user-owned install prefix for --user-mode on macOS:
#   1. Homebrew's /opt/homebrew (overridable via USER_MODE_HOMEBREW_PREFIX in
#      tests) when <prefix>/bin exists and is writable/user-owned (and
#      <prefix>/lib, or <prefix> when lib does not yet exist, is likewise
#      writable/user-owned for the superman source tree);
#   2. otherwise <user-home>/.local (~/.local/bin and ~/.local/lib/superman).
select_user_mode_prefix() {
  local hb_prefix="${USER_MODE_HOMEBREW_PREFIX:-/opt/homebrew}"
  local base_home=""
  if user_mode_dir_usable "$hb_prefix/bin"; then
    if [ -e "$hb_prefix/lib" ] || [ -L "$hb_prefix/lib" ]; then
      if user_mode_dir_usable "$hb_prefix/lib"; then
        printf '%s' "${hb_prefix%/}"
        return 0
      fi
    elif user_mode_dir_usable "$hb_prefix"; then
      printf '%s' "${hb_prefix%/}"
      return 0
    fi
  fi
  base_home="${HOME:-}"
  if [ -z "$base_home" ]; then
    base_home="$(user_home "$(id -un)" 2>/dev/null || true)"
  fi
  case "$base_home" in
    /*)
      if [ -d "$base_home" ]; then
        base_home="$( (cd "$base_home" 2>/dev/null && pwd -P) || printf '%s' "$base_home" )"
      fi
      printf '%s/.local' "${base_home%/}"
      return 0
      ;;
  esac
  log_stderr "ERROR: cannot determine an absolute user home directory for --user-mode prefix"
  return 1
}

# Validate and apply --user-mode settings. Default mode is untouched unless a
# previous configure_user_mode call in the same shell session had enabled user
# mode, in which case default paths are restored.
configure_user_mode() {
  if [ "${USER_MODE:-0}" != "1" ]; then
    if [ "${USER_MODE_APPLIED:-0}" = "1" ]; then
      USER_MODE_APPLIED=0
      USER_MODE_PREFIX=""
      USER_MODE_BIN_DIR=""
      PROVISION_SUDO="$DEFAULT_PROVISION_SUDO"
      if [ -z "${ARCHGATE_INSTALL_PATH_EXPLICIT:-}" ]; then
        ARCHGATE_INSTALL_PATH="$DEFAULT_ARCHGATE_INSTALL_PATH"
      fi
      if [ -z "${DENO_INSTALL_PATH_EXPLICIT:-}" ]; then
        DENO_INSTALL_PATH="$DEFAULT_DENO_INSTALL_PATH"
      fi
      if [ -z "${SUPERMAN_INSTALL_PATH_EXPLICIT:-}" ]; then
        SUPERMAN_INSTALL_PATH="$DEFAULT_SUPERMAN_INSTALL_PATH"
      fi
      if [ -z "${SUPERMAN_INSTALL_ROOT_EXPLICIT:-}" ]; then
        SUPERMAN_INSTALL_ROOT="$DEFAULT_SUPERMAN_INSTALL_ROOT"
      fi
    fi
    return 0
  fi

  if [ "$uname_s" != "Darwin" ]; then
    log "ERROR: --user-mode is only supported on macOS (Darwin), not '$uname_s'"
    exit 1
  fi
  if [ "$(id -u)" -eq 0 ]; then
    log "ERROR: --user-mode must run as a non-root user without sudo (current uid is 0)"
    exit 1
  fi

  PROVISION_SUDO=""
  if ! USER_MODE_PREFIX="$(select_user_mode_prefix)"; then
    exit 1
  fi
  USER_MODE_BIN_DIR="${USER_MODE_PREFIX}/bin"
  if [ -z "${ARCHGATE_INSTALL_PATH_EXPLICIT:-}" ] &&
    [ "$ARCHGATE_INSTALL_PATH" = "$DEFAULT_ARCHGATE_INSTALL_PATH" ]; then
    ARCHGATE_INSTALL_PATH="${USER_MODE_BIN_DIR}/archgate"
  fi
  if [ -z "${DENO_INSTALL_PATH_EXPLICIT:-}" ] &&
    [ "$DENO_INSTALL_PATH" = "$DEFAULT_DENO_INSTALL_PATH" ]; then
    DENO_INSTALL_PATH="${USER_MODE_BIN_DIR}/deno"
  fi
  if [ -z "${SUPERMAN_INSTALL_PATH_EXPLICIT:-}" ] &&
    [ "$SUPERMAN_INSTALL_PATH" = "$DEFAULT_SUPERMAN_INSTALL_PATH" ]; then
    SUPERMAN_INSTALL_PATH="${USER_MODE_BIN_DIR}/superman"
  fi
  if [ -z "${SUPERMAN_INSTALL_ROOT_EXPLICIT:-}" ] &&
    [ "$SUPERMAN_INSTALL_ROOT" = "$DEFAULT_SUPERMAN_INSTALL_ROOT" ]; then
    SUPERMAN_INSTALL_ROOT="${USER_MODE_PREFIX}/lib/superman"
  fi
  USER_MODE_APPLIED=1
  log "user mode enabled (no sudo): prefix=${USER_MODE_PREFIX}, bin=${USER_MODE_BIN_DIR}"
}

# Assert that a directory holding a --user-mode tool is not a symlink, is not
# world-writable, and is owned by the runner user or the current user.
# Group-writable (0775) is permitted because Apple silicon Homebrew uses
# 0775 (<owner>:admin) on /opt/homebrew/bin and /opt/homebrew/lib.
assert_dir_user_protected() {
  local raw_dir="$1" label="$2" dir mode owner invoking other_bit matched=0 r_owner
  if [ -L "$raw_dir" ]; then
    log "ERROR: $raw_dir is a symlink; refusing to install $label through a symlinked directory"
    return 1
  fi
  if [ -d "$raw_dir" ]; then
    dir="$( (cd "$raw_dir" 2>/dev/null && pwd -P) || printf '%s' "$raw_dir" )"
  else
    dir="$raw_dir"
  fi
  mode="$(path_mode "$dir")"
  if [ -z "$mode" ]; then
    log "ERROR: could not read the mode of $dir"
    log "ERROR: the directory that holds $label could not be checked"
    return 1
  fi
  mode="${mode: -3}"
  other_bit="${mode:2:1}"
  case "$other_bit" in
    2 | 3 | 6 | 7)
      log "ERROR: $dir is writable by every user on this host"
      log "ERROR: any local account could replace $label"
      return 1
      ;;
  esac
  owner="$(path_owner "$dir")"
  invoking="$(id -un)"
  if [ -n "$owner" ] && [ "$owner" = "$invoking" ]; then
    matched=1
  fi
  if [ "$matched" -eq 0 ]; then
    while IFS= read -r r_owner; do
      [ -n "$r_owner" ] || continue
      [ "$(id -u "$r_owner" 2>/dev/null || true)" = "0" ] && continue
      if [ "$owner" = "$r_owner" ]; then
        matched=1
        break
      fi
    done < <(runner_home_owners)
  fi
  if [ "$matched" -eq 0 ]; then
    log "ERROR: $dir is owned by '${owner:-unknown}', expected runner user or current user ($invoking) in --user-mode"
    return 1
  fi
  log "verified: $dir is owned by $owner and is not world-writable (--user-mode)"
}

assert_install_dir_protected() {
  if [ "${USER_MODE:-0}" = "1" ]; then
    assert_dir_user_protected "$@"
  else
    assert_dir_root_protected "$@"
  fi
}

ensure_install_dir() {
  local dir="$1"
  if [ "${USER_MODE:-0}" = "1" ]; then
    (umask 022 && mkdir -p "$dir")
  else
    run_privileged mkdir -p -m 0755 "$dir"
  fi
}

run_install_write() {
  if [ "${USER_MODE:-0}" = "1" ]; then
    "$@"
  else
    run_privileged "$@"
  fi
}

verify_user_mode_binary() {
  local bin_path="$1" tool_name="$2"
  local bin_dir owner invoking mode other_bit matched=0 r_owner
  if [ -L "$bin_path" ]; then
    log "ERROR: $bin_path is a symlink; refusing symlinked $tool_name binary"
    return 1
  fi
  if [ ! -f "$bin_path" ]; then
    log "ERROR: $bin_path does not exist or is not a regular file"
    return 1
  fi
  if [ ! -x "$bin_path" ]; then
    log "ERROR: $bin_path is not executable"
    return 1
  fi
  mode="$(path_mode "$bin_path")"
  if [ -z "$mode" ]; then
    log "ERROR: could not read the mode of $bin_path"
    return 1
  fi
  mode="${mode: -3}"
  other_bit="${mode:2:1}"
  case "$other_bit" in
    2 | 3 | 6 | 7)
      log "ERROR: $bin_path is world-writable (mode $mode)"
      return 1
      ;;
  esac
  bin_dir="$(dirname "$bin_path")"
  if ! assert_dir_user_protected "$bin_dir" "$bin_path"; then
    return 1
  fi
  owner="$(path_owner "$bin_path")"
  invoking="$(id -un)"
  if [ -n "$owner" ] && [ "$owner" = "$invoking" ]; then
    matched=1
  fi
  if [ "$matched" -eq 0 ]; then
    while IFS= read -r r_owner; do
      [ -n "$r_owner" ] || continue
      [ "$(id -u "$r_owner" 2>/dev/null || true)" = "0" ] && continue
      if [ "$owner" = "$r_owner" ]; then
        matched=1
        break
      fi
    done < <(runner_home_owners)
  fi
  if [ "$matched" -eq 0 ]; then
    log "ERROR: $bin_path is owned by '${owner:-unknown}', expected runner user or current user ($invoking) in --user-mode"
    return 1
  fi
  log "verified: $bin_path is owned by $owner and executable (--user-mode)"
}

verify_user_mode_superman_tree() {
  local tree_dir="$1" entry="$1/src/main.ts" owner invoking mode other_bit matched=0 r_owner
  if ! assert_dir_user_protected "$(dirname "$SUPERMAN_INSTALL_ROOT")" "$SUPERMAN_INSTALL_ROOT" ||
    ! assert_dir_user_protected "$SUPERMAN_INSTALL_ROOT" "$tree_dir" ||
    ! assert_dir_user_protected "$tree_dir" "$entry" ||
    ! assert_dir_user_protected "$tree_dir/src" "$entry"; then
    return 1
  fi
  if [ -L "$entry" ] || [ ! -f "$entry" ] || [ ! -r "$entry" ]; then
    log "ERROR: $entry is missing, symlinked, or unreadable"
    return 1
  fi
  mode="$(path_mode "$entry")"
  if [ -z "$mode" ]; then
    log "ERROR: could not read the mode of $entry"
    return 1
  fi
  mode="${mode: -3}"
  other_bit="${mode:2:1}"
  case "$other_bit" in
    2 | 3 | 6 | 7)
      log "ERROR: $entry is world-writable (mode $mode)"
      return 1
      ;;
  esac
  owner="$(path_owner "$entry")"
  invoking="$(id -un)"
  if [ -n "$owner" ] && [ "$owner" = "$invoking" ]; then
    matched=1
  fi
  if [ "$matched" -eq 0 ]; then
    while IFS= read -r r_owner; do
      [ -n "$r_owner" ] || continue
      [ "$(id -u "$r_owner" 2>/dev/null || true)" = "0" ] && continue
      if [ "$owner" = "$r_owner" ]; then
        matched=1
        break
      fi
    done < <(runner_home_owners)
  fi
  if [ "$matched" -eq 0 ]; then
    log "ERROR: $entry is owned by '${owner:-unknown}', expected runner user or current user ($invoking) in --user-mode"
    return 1
  fi
}

verify_user_mode_runner_path() {
  local install_dir="$1" tool_name="$2" expected_path="$3"
  local runner_dir path_file folded entry candidate resolved
  local -a path_entries=()
  while IFS= read -r runner_dir; do
    [ -n "$runner_dir" ] || continue
    path_file="$runner_dir/.path"
    [ -f "$path_file" ] || continue
    if ! path_file_has "$path_file" "$install_dir"; then
      log "ERROR: $install_dir is not in $path_file"
      log "ERROR: the runner service builds the job PATH from that file"
      return 1
    fi
    folded="$(tr '\n' ':' <"$path_file" 2>/dev/null || true)"
    resolved=""
    path_entries=()
    IFS=: read -r -a path_entries <<<"$folded" || true
    if [ "${#path_entries[@]}" -gt 0 ]; then
      for entry in "${path_entries[@]}"; do
        [ -n "$entry" ] || continue
        candidate="${entry%/}/$tool_name"
        if [ -f "$candidate" ] && [ -x "$candidate" ]; then
          resolved="$candidate"
          break
        fi
      done
    fi
    if [ -z "$resolved" ]; then
      log "ERROR: $path_file does not resolve $tool_name to an executable file (expected $expected_path)"
      return 1
    fi
    if [ "$resolved" != "$expected_path" ]; then
      log "ERROR: $path_file resolves $tool_name to $resolved, not to $expected_path"
      return 1
    fi
  done < <(runner_home_dirs)
  return 0
}

effective_job_path() {
  if [ "${USER_MODE:-0}" = "1" ] && [ -n "${USER_MODE_BIN_DIR:-}" ]; then
    printf '%s:%s' "$USER_MODE_BIN_DIR" "$DEFAULT_JOB_PATH"
  else
    printf '%s' "$DEFAULT_JOB_PATH"
  fi
}

assert_host_install_path_on_job_path() {
  local install_path="$1" tool_name="$2" install_dir active_path
  install_dir="$(dirname "$install_path")"
  active_path="$(effective_job_path)"
  case ":${active_path}:" in
    *":${install_dir}:"*) return 0 ;;
  esac
  if [ "${USER_MODE:-0}" = "1" ]; then
    log "ERROR: $install_dir is not on the user-mode job PATH ($active_path)"
    log "ERROR: jobs that call '$tool_name' would fail with '$tool_name: not found'"
  else
    log "ERROR: $install_dir is not on the default job PATH"
    log "ERROR: jobs that call '$tool_name' would fail with '$tool_name: not found'"
    log "ERROR: the default job PATH is $DEFAULT_JOB_PATH"
  fi
  return 1
}

repair_host_binary() {
  local binary_path="$1" owner_spec
  if [ "${USER_MODE:-0}" = "1" ]; then
    if ! chmod 0755 "$binary_path"; then
      log "ERROR: could not make $binary_path executable"
      return 1
    fi
    if ! verify_user_mode_binary "$binary_path" "${binary_path##*/}"; then
      return 1
    fi
    return 0
  fi
  owner_spec="$(root_owner_spec)"
  if ! run_privileged chmod 0755 "$binary_path"; then
    log "ERROR: could not make $binary_path world executable"
    return 1
  fi
  if ! run_privileged chown "$owner_spec" "$binary_path"; then
    log "ERROR: could not set the owner of $binary_path to $owner_spec"
    return 1
  fi
}

world_readable() {
  local file="$1" mode other
  mode="$(path_mode "$file")"
  [ -n "$mode" ] || return 1
  other="${mode: -1}"
  case "$other" in
    4 | 5 | 6 | 7) return 0 ;;
    *) return 1 ;;
  esac
}

job_path_binary() {
  local name="$1" dir active_path
  active_path="$(effective_job_path)"
  local IFS=:
  for dir in $active_path; do
    if [ -x "$dir/$name" ]; then
      printf '%s' "$dir/$name"
      return 0
    fi
  done
  return 1
}

# Download an HTTPS asset using curl, falling back to Node's built-in fetch
# on minimal containers (such as r3dlex-linux-arm64-mini-*) that ship node
# and git without curl.
download_https_file() {
  local url="$1" dest="$2"
  case "$url" in
    https://*) ;;
    *)
      log "ERROR: refusing non-HTTPS download URL: $url"
      return 1
      ;;
  esac
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$url" -o "$dest"
    return $?
  fi
  if command -v node >/dev/null 2>&1; then
    # shellcheck disable=SC2016
    node -e '
      const fs = require("node:fs");
      const [url, dest] = process.argv.slice(1);
      fetch(url, { redirect: "follow" }).then(async (res) => {
        if (!res.ok) {
          process.stderr.write(`HTTP ${res.status} for ${url}\n`);
          process.exit(1);
        }
        fs.writeFileSync(dest, Buffer.from(await res.arrayBuffer()));
      }).catch((err) => {
        process.stderr.write(`${err.message}\n`);
        process.exit(1);
      });
    ' -- "$url" "$dest"
    return $?
  fi
  log "ERROR: neither curl nor node is available to download $url"
  return 1
}

# Extract a single named member from a .zip archive without relying on
# host-specific tools: tries unzip, then python3 zipfile, then Node's
# built-in node:zlib inflateRawSync (matching Superman's deno-bootstrap
# zip extractor for minimal Node-only container runners).
extract_zip_entry() {
  local zip_file="$1" entry_name="$2" dest_file="$3"
  if command -v unzip >/dev/null 2>&1; then
    if unzip -p "$zip_file" "$entry_name" >"$dest_file"; then
      [ -s "$dest_file" ] && return 0
    fi
    return 1
  fi
  if command -v node >/dev/null 2>&1; then
    # shellcheck disable=SC2016
    node -e '
      const fs = require("node:fs");
      const zlib = require("node:zlib");
      const [zipPath, wanted, outPath] = process.argv.slice(1);
      const buf = fs.readFileSync(zipPath);
      let eocd = -1;
      for (let i = buf.length - 22; i >= 0 && i >= buf.length - 22 - 0xffff; i--) {
        if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
      }
      if (eocd < 0) throw new Error("not a zip archive");
      const count = buf.readUInt16LE(eocd + 10);
      let at = buf.readUInt32LE(eocd + 16);
      for (let idx = 0; idx < count; idx++) {
        if (at + 46 > buf.length || buf.readUInt32LE(at) !== 0x02014b50) {
          throw new Error("malformed zip central directory");
        }
        const method = buf.readUInt16LE(at + 10);
        const compSize = buf.readUInt32LE(at + 20);
        const uncompSize = buf.readUInt32LE(at + 24);
        const nameLen = buf.readUInt16LE(at + 28);
        const extraLen = buf.readUInt16LE(at + 30);
        const commentLen = buf.readUInt16LE(at + 32);
        const localOff = buf.readUInt32LE(at + 42);
        const name = buf.subarray(at + 46, at + 46 + nameLen).toString("utf8");
        at += 46 + nameLen + extraLen + commentLen;
        if (name !== wanted) continue;
        if (localOff + 30 > buf.length || buf.readUInt32LE(localOff) !== 0x04034b50) {
          throw new Error("malformed zip local header");
        }
        const lName = buf.readUInt16LE(localOff + 26);
        const lExtra = buf.readUInt16LE(localOff + 28);
        const start = localOff + 30 + lName + lExtra;
        const raw = buf.subarray(start, start + compSize);
        const out = method === 0 ? Buffer.from(raw) : method === 8 ? zlib.inflateRawSync(raw) : null;
        if (!out || out.length !== uncompSize) throw new Error("zip entry inflate mismatch");
        fs.writeFileSync(outPath, out, { mode: 0o755 });
        process.exit(0);
      }
      throw new Error(`entry ${wanted} not found in zip`);
    ' -- "$zip_file" "$entry_name" "$dest_file"
    return $?
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import pathlib, sys, zipfile
zip_path, wanted, out_path = sys.argv[1:4]
with zipfile.ZipFile(zip_path) as zf:
    data = zf.read(wanted)
path = pathlib.Path(out_path)
path.write_bytes(data)
path.chmod(0o755)
' "$zip_file" "$entry_name" "$dest_file"
    return $?
  fi
  log "ERROR: none of unzip, node, or python3 is available to unpack $zip_file"
  return 1
}

# Extract a single named member from a .tar.gz archive without relying on
# host-specific tools: tries tar, then a Node fallback (zlib gunzip plus
# a minimal tar reader) for minimal Node-only containers such as
# r3dlex-linux-arm64-mini-* (node and git, no python3), then python3
# tarfile. A `tar` that EXISTS but cannot decompress — GNU tar execs an
# external `gzip` for -z, and a minimal container can have tar without
# gzip — falls through to the Node and Python fallbacks instead of
# failing, because that is exactly the state they exist for. Member
# names are compared after normalizing a leading `./` (plain `tar`
# matches `./member` and `member` alike). GNU longname and pax path
# records are honoured so long member names resolve too.
extract_tar_gz_entry() {
  local tar_file="$1" entry_name="${2#./}" dest_file="$3"
  local tar_err_file="" tar_err=""
  if command -v tar >/dev/null 2>&1; then
    tar_err_file="$(mktemp)"
    if { tar -xzf "$tar_file" -O "$entry_name" >"$dest_file" 2>"$tar_err_file" ||
      tar -xzf "$tar_file" -O "./$entry_name" >"$dest_file" 2>>"$tar_err_file"; } &&
      [ -s "$dest_file" ]; then
      rm -f "$tar_err_file"
      return 0
    fi
    tar_err="$(head -1 "$tar_err_file" 2>/dev/null || true)"
    rm -f "$tar_err_file" "$dest_file"
  fi
  if command -v node >/dev/null 2>&1; then
    # shellcheck disable=SC2016
    node -e '
      const fs = require("node:fs");
      const zlib = require("node:zlib");
      const [tarPath, wantedRaw, outPath] = process.argv.slice(1);
      const norm = (s) => s.replace(/^(\.\/)+/, "");
      const wanted = norm(wantedRaw);
      const raw = zlib.gunzipSync(fs.readFileSync(tarPath));
      const str = (buf) => buf.toString("utf8").split("\0")[0];
      let at = 0;
      let longName = null;
      while (at + 512 <= raw.length) {
        const header = raw.subarray(at, at + 512);
        if (header.every((b) => b === 0)) break;
        const name = str(header.subarray(0, 100));
        const size = parseInt(str(header.subarray(124, 136)).trim(), 8) || 0;
        const type = String.fromCharCode(header[156]);
        const prefix = str(header.subarray(345, 500));
        const dataStart = at + 512;
        const data = raw.subarray(dataStart, dataStart + size);
        at = dataStart + Math.ceil(size / 512) * 512;
        if (type === "L") {
          longName = data.toString("utf8").split("\0")[0];
          continue;
        }
        if (type === "x") {
          const m = data.toString("utf8").match(/[0-9]+ path=([^\n]+)\n/);
          if (m) longName = m[1];
          continue;
        }
        const fullName = longName || (prefix ? `${prefix}/${name}` : name);
        longName = null;
        if (type !== "0" && type !== "\0") continue;
        if (norm(fullName) === wanted) {
          fs.writeFileSync(outPath, data, { mode: 0o755 });
          process.exit(0);
        }
      }
      process.stderr.write(`entry ${wanted} not found in tar\n`);
      process.exit(1);
    ' -- "$tar_file" "$entry_name" "$dest_file" && [ -s "$dest_file" ] && return 0
    rm -f "$dest_file"
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import os, sys, tarfile
tar_path, wanted_raw, out_path = sys.argv[1:4]
def norm(s: str) -> str:
    while s.startswith("./"):
        s = s[2:]
    return s
wanted = norm(wanted_raw)
with tarfile.open(tar_path, "r:gz") as tf:
    member = next((m for m in tf.getmembers() if m.isfile() and norm(m.name) == wanted), None)
    if member is None:
        sys.stderr.write(f"entry {wanted} not found in tar\n")
        sys.exit(1)
    extracted = tf.extractfile(member)
    assert extracted is not None
    data = extracted.read()
with open(out_path, "wb") as fh:
    fh.write(data)
os.chmod(out_path, 0o755)
' "$tar_file" "$entry_name" "$dest_file" && [ -s "$dest_file" ] && return 0
    rm -f "$dest_file"
  fi
  log "ERROR: none of tar, node, or python3 could extract $entry_name from $tar_file${tar_err:+ (tar: $tar_err)}"
  return 1
}

deno_version() {
  if [ "$DENO_VERSION" = "latest" ] || [ -z "$DENO_VERSION" ]; then
    log_stderr "ERROR: DENO_VERSION=latest is not supported: the Deno install is pinned"
    log_stderr "ERROR: set DENO_VERSION to a release recorded in deno_expected_sha256"
    return 1
  fi
  printf '%s' "${DENO_VERSION#v}"
}

deno_platform() {
  case "${uname_s}-${uname_m}" in
    Linux-aarch64 | Linux-arm64) printf 'linux-arm64' ;;
    Linux-x86_64 | Linux-amd64) printf 'linux-x64' ;;
    Darwin-arm64 | Darwin-aarch64) printf 'darwin-arm64' ;;
    *)
      log_stderr "ERROR: unsupported platform '${uname_s}/${uname_m}' for pinned Deno install"
      return 1
      ;;
  esac
}

deno_target() {
  case "$1" in
    linux-arm64) printf 'aarch64-unknown-linux-gnu' ;;
    linux-x64) printf 'x86_64-unknown-linux-gnu' ;;
    darwin-arm64) printf 'aarch64-apple-darwin' ;;
    *) return 1 ;;
  esac
}

# Exact archive sha256 pins from .superman/ci/tool-assets.json (Deno 2.9.9).
deno_expected_sha256() {
  local version="$1" platform="$2"
  case "${version}-${platform}" in
    2.9.9-darwin-arm64)
      printf '09a92f9c78ae8f6215631156dd5585f038aa81f9e20d185d6f8a7dcfe925e17f'
      ;;
    2.9.9-linux-x64)
      printf '96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909'
      ;;
    2.9.9-linux-arm64)
      printf '038787cef2029b4c8260abfea17bbfd7b7af2d62e023d4d629d0006848c36df1'
      ;;
    *)
      return 1
      ;;
  esac
}

# Exact extracted binary sha256 pins from .superman/ci/tool-assets.json (Deno 2.9.9).
deno_binary_sha256() {
  local version="$1" platform="$2"
  case "${version}-${platform}" in
    2.9.9-darwin-arm64)
      printf 'ae2721a7c8ab143131475fe3c28f36ac8b8a0fc0570821cb441e39e2f9e7f98d'
      ;;
    2.9.9-linux-x64)
      printf 'db2a5857522380eb5181819a52be76d0d2dec03145873e0da95a322bf9ebd730'
      ;;
    2.9.9-linux-arm64)
      printf 'f09244447cc8b457198f4979fd1533b7ad6d65816ac5260aecbe8d1d508e12a5'
      ;;
    *)
      return 1
      ;;
  esac
}

deno_file_matches_pin() {
  local version="$1" platform="$2" actual expected
  [ -f "$DENO_INSTALL_PATH" ] || return 1
  [ -L "$DENO_INSTALL_PATH" ] && return 1
  expected="$(deno_binary_sha256 "$version" "$platform" || true)"
  [ -n "$expected" ] || return 1
  actual="$(file_sha256 "$DENO_INSTALL_PATH")" || return 1
  [ "$actual" = "$expected" ]
}

install_deno_release() {
  local tmpdir="$1" version="$2" platform="$3" asset="$4" url="$5"
  local expected_zip actual_zip expected_bin actual_bin binary install_dir staged

  expected_zip="$(deno_expected_sha256 "$version" "$platform" || true)"
  expected_bin="$(deno_binary_sha256 "$version" "$platform" || true)"
  if [ -z "$expected_zip" ] || [ -z "$expected_bin" ]; then
    log "ERROR: no pinned sha256 for Deno ${version} ${platform}"
    return 1
  fi
  if ! download_https_file "$url" "$tmpdir/$asset"; then
    log "ERROR: the download of $asset failed"
    return 1
  fi
  if ! actual_zip="$(file_sha256 "$tmpdir/$asset")"; then
    log "ERROR: could not compute the sha256 of $asset"
    return 1
  fi
  if [ "$actual_zip" != "$expected_zip" ]; then
    log "ERROR: sha256 mismatch for $asset"
    log "ERROR: expected $expected_zip"
    log "ERROR: got      $actual_zip"
    return 1
  fi
  binary="$tmpdir/deno"
  if ! extract_zip_entry "$tmpdir/$asset" "deno" "$binary"; then
    log "ERROR: could not unpack deno from $asset"
    return 1
  fi
  if ! actual_bin="$(file_sha256 "$binary")"; then
    log "ERROR: could not compute the sha256 of the unpacked deno binary"
    return 1
  fi
  if [ "$actual_bin" != "$expected_bin" ]; then
    log "ERROR: binary sha256 mismatch for deno (${version} ${platform})"
    log "ERROR: expected $expected_bin"
    log "ERROR: got      $actual_bin"
    return 1
  fi
  log "verified: $asset matches archive sha256 $actual_zip and binary sha256 $actual_bin"

  install_dir="$(dirname "$DENO_INSTALL_PATH")"
  if ! ensure_install_dir "$install_dir"; then
    log "ERROR: could not create $install_dir"
    return 1
  fi
  if ! assert_install_dir_protected "$install_dir" "$DENO_INSTALL_PATH"; then
    if [ "${USER_MODE:-0}" = "1" ]; then
      log "ERROR: Deno was not installed into a user-protected directory"
    else
      log "ERROR: Deno was not installed into a root-protected directory"
    fi
    return 1
  fi
  staged="${DENO_INSTALL_PATH}.new.$$"
  if ! run_install_write install -m 0755 "$binary" "$staged"; then
    log "ERROR: could not stage deno to $staged"
    run_install_write rm -f "$staged" || true
    return 1
  fi
  if ! run_install_write mv -f "$staged" "$DENO_INSTALL_PATH"; then
    log "ERROR: could not install deno to $DENO_INSTALL_PATH"
    run_install_write rm -f "$staged" || true
    return 1
  fi
}

ensure_deno() {
  local version platform target asset url tmpdir previous_exit_trap
  if ! version="$(deno_version)"; then
    exit 1
  fi
  if ! platform="$(deno_platform)"; then
    exit 1
  fi
  target="$(deno_target "$platform")" || {
    log "ERROR: no Deno target triple for $platform"
    exit 1
  }
  if ! assert_host_install_path_on_job_path "$DENO_INSTALL_PATH" "deno"; then
    exit 1
  fi
  if ! deno_expected_sha256 "$version" "$platform" >/dev/null ||
    ! deno_binary_sha256 "$version" "$platform" >/dev/null; then
    log "ERROR: no pinned sha256 for Deno ${version} ${platform}"
    log "ERROR: add the archive and binary digests from .superman/ci/tool-assets.json"
    exit 1
  fi

  if [ -e "$DENO_INSTALL_PATH" ] || [ -L "$DENO_INSTALL_PATH" ]; then
    if ! assert_install_dir_protected "$(dirname "$DENO_INSTALL_PATH")" "$DENO_INSTALL_PATH"; then
      exit 1
    fi
    if [ ! -L "$DENO_INSTALL_PATH" ] && [ -f "$DENO_INSTALL_PATH" ] &&
      deno_file_matches_pin "$version" "$platform"; then
      log "deno ${version} already present at $DENO_INSTALL_PATH"
      if ! repair_host_binary "$DENO_INSTALL_PATH"; then
        exit 1
      fi
      return
    fi
    log "replacing Deno at $DENO_INSTALL_PATH (the on-disk file is not the pinned binary)"
  else
    log "installing Deno ${version} (${platform})"
  fi

  asset="deno-${target}.zip"
  url="https://github.com/denoland/deno/releases/download/v${version}/${asset}"

  tmpdir="$(mktemp -d)"
  previous_exit_trap="$(trap -p EXIT)"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmpdir'" EXIT
  if ! install_deno_release "$tmpdir" "$version" "$platform" "$asset" "$url"; then
    rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
    restore_exit_trap "$previous_exit_trap"
    exit 1
  fi
  rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
  restore_exit_trap "$previous_exit_trap"
  if ! repair_host_binary "$DENO_INSTALL_PATH"; then
    exit 1
  fi
  log "deno $("$DENO_INSTALL_PATH" --version | head -1) installed to $DENO_INSTALL_PATH"
}

superman_commit() {
  case "$SUPERMAN_COMMIT" in
    [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f])
      printf '%s' "$SUPERMAN_COMMIT"
      return 0
      ;;
  esac
  log_stderr "ERROR: SUPERMAN_COMMIT must be a full 40-character lowercase hex commit SHA (got '$SUPERMAN_COMMIT')"
  log_stderr "ERROR: mutable refs such as latest, main or HEAD are refused"
  return 1
}

superman_repo_slug() {
  if [[ "$SUPERMAN_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    printf '%s' "$SUPERMAN_REPO"
    return 0
  fi
  log_stderr "ERROR: invalid SUPERMAN_REPO '$SUPERMAN_REPO' (expected owner/repo)"
  return 1
}

# Recorded sha256 of https://github.com/r3dlex/superman/archive/<commit>.tar.gz.
superman_recorded_source_sha256() {
  local commit="$1"
  case "$commit" in
    6505e6b9400bc2c8fa5f8edb4c7deb2f7650a846)
      printf '57cb3bf97b03ce843630b30798d4eaa4860644a05f384ed71e08aa6d05259b3f'
      ;;
    *)
      return 1
      ;;
  esac
}

superman_expected_source_sha256() {
  local commit="$1" recorded=""
  recorded="$(superman_recorded_source_sha256 "$commit" || true)"
  if [ -n "$SUPERMAN_SOURCE_SHA256" ]; then
    if ! [[ "$SUPERMAN_SOURCE_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
      log_stderr "ERROR: SUPERMAN_SOURCE_SHA256 must be a 64-character lowercase hex sha256"
      return 1
    fi
    if [ -n "$recorded" ] && [ "$SUPERMAN_SOURCE_SHA256" != "$recorded" ]; then
      log_stderr "ERROR: SUPERMAN_SOURCE_SHA256 disagrees with the recorded sha256 for $commit"
      return 1
    fi
    printf '%s' "$SUPERMAN_SOURCE_SHA256"
    return 0
  fi
  if [ -n "$recorded" ]; then
    printf '%s' "$recorded"
    return 0
  fi
  log_stderr "ERROR: no pinned sha256 for Superman commit $commit"
  log_stderr "ERROR: record the archive digest in superman_recorded_source_sha256 or pass a verified 64-hex SUPERMAN_SOURCE_SHA256"
  return 1
}

# Render the startup-neutralized POSIX sh launcher matching Superman's
# .superman/release/manifest.json sourceLaunch contract:
# - scrubs forbidden Deno/Node/linker startup controls via /usr/bin/env -i;
# - preserves only allowlisted CI/caller variables without word-splitting;
# - uses SUPERMAN_DENO_BIN when set and falls back to DENO_INSTALL_PATH only
#   for executing Deno itself, so `superman doctor` still catches a runner
#   whose environment failed to export SUPERMAN_DENO_BIN.
render_superman_launcher() {
  local entrypoint="$1" default_deno="$2"
  local q_entry q_deno
  q_entry="$(quote_for_shell "$entrypoint")"
  q_deno="$(quote_for_shell "$default_deno")"
  cat <<EOF
#!/bin/sh
set -eu
SUPERMAN_ENTRYPOINT=$q_entry
DEFAULT_DENO_BIN=$q_deno
deno_exec="\${SUPERMAN_DENO_BIN:-\$DEFAULT_DENO_BIN}"
if [ ! -x "\$deno_exec" ]; then
  printf 'superman: pinned deno runtime is missing or not executable at %s\n' "\$deno_exec" >&2
  exit 127
fi
if [ ! -f "\$SUPERMAN_ENTRYPOINT" ]; then
  printf 'superman: pinned entrypoint is missing at %s\n' "\$SUPERMAN_ENTRYPOINT" >&2
  exit 127
fi
PATH="\${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
export PATH
set -- \\
  "DENO_NO_UPDATE_CHECK=1" \\
  "DENO_NO_PACKAGE_JSON=1" \\
  "DENO_NO_PROMPT=1" \\
  "\$deno_exec" run \\
  --no-prompt --no-config --no-lock --no-npm --no-remote \\
  --allow-read --allow-write --allow-env --allow-run --allow-net=api.github.com \\
  "\$SUPERMAN_ENTRYPOINT" "\$@"
for _var in \\
  PATH HOME TMPDIR USER LOGNAME LANG LC_ALL CI NO_COLOR \\
  RUNNER_TEMP RUNNER_NAME RUNNER_OS RUNNER_ARCH \\
  GITHUB_ACTIONS GITHUB_EVENT_NAME GITHUB_EVENT_PATH \\
  GITHUB_REF GITHUB_REF_NAME GITHUB_REF_TYPE GITHUB_HEAD_REF GITHUB_BASE_REF \\
  GITHUB_SHA GITHUB_WORKSPACE GITHUB_REPOSITORY GITHUB_RUN_ID GITHUB_RUN_ATTEMPT \\
  HEAD_REF BASE_REF HEAD_SHA BASE_SHA \\
  GH_TOKEN GITHUB_TOKEN GH_CONFIG_DIR CLAUDE_CONFIG_DIR \\
  ARCHGATE_BIN ARCHGATE_TELEMETRY TRIVY_BIN TRIVY_CACHE_DIR \\
  SUPERMAN_DENO_BIN SUPERMAN_NODE_BIN SUPERMAN_APP_ID SUPERMAN_APP_INSTALLATION_ID \\
  SUPERMAN_APP_KEY_PATH SUPERMAN_LEG SUPERMAN_WORKFLOW SUPERMAN_JOB \\
  SUPERMAN_NIGHTLY_UNCACHED SUPERMAN_COVERAGE_REPORT COVERAGE_MODE
do
  eval 'if [ "\${'"\$_var"'+x}" = "x" ]; then set -- "'"\$_var"'=\$'"\$_var"'" "\$@"; fi'
done
exec /usr/bin/env -i "\$@"
EOF
}

superman_tree_matches_pin() {
  local tree_dir="$1" expected_sha="$2" stamp=""
  [ ! -L "$tree_dir" ] || return 1
  [ -d "$tree_dir" ] || return 1
  [ -f "$tree_dir/src/main.ts" ] || return 1
  [ -f "$tree_dir/.superman-source-sha256" ] || return 1
  [ ! -L "$tree_dir/.superman-source-sha256" ] || return 1
  IFS= read -r stamp <"$tree_dir/.superman-source-sha256" 2>/dev/null || return 1
  [ "$stamp" = "$expected_sha" ]
}

install_superman_release() {
  local tmpdir="$1" repo="$2" commit="$3" expected_sha="$4" tree_dir="$5" launcher_file="$6"
  local archive url actual_sha unpacked owner_spec install_dir staged_tree old_tree staged_bin

  archive="$tmpdir/superman-${commit}.tar.gz"
  url="https://github.com/${repo}/archive/${commit}.tar.gz"

  if ! superman_tree_matches_pin "$tree_dir" "$expected_sha"; then
    if ! download_https_file "$url" "$archive"; then
      log "ERROR: the download of Superman source archive $url failed"
      return 1
    fi
    if ! actual_sha="$(file_sha256 "$archive")"; then
      log "ERROR: could not compute the sha256 of $archive"
      return 1
    fi
    if [ "$actual_sha" != "$expected_sha" ]; then
      log "ERROR: sha256 mismatch for Superman archive ${commit}.tar.gz"
      log "ERROR: expected $expected_sha"
      log "ERROR: got      $actual_sha"
      return 1
    fi
    mkdir -p "$tmpdir/unpack"
    if ! tar -xzf "$archive" -C "$tmpdir/unpack"; then
      log "ERROR: could not unpack Superman archive $archive"
      return 1
    fi
    unpacked="$tmpdir/unpack/superman-${commit}"
    if [ ! -d "$unpacked" ]; then
      # Support repositories whose archive root directory uses the repo name.
      local cand
      for cand in "$tmpdir/unpack"/*; do
        if [ -d "$cand" ]; then
          unpacked="$cand"
          break
        fi
      done
    fi
    if [ -z "$unpacked" ] || [ ! -f "$unpacked/src/main.ts" ]; then
      log "ERROR: Superman archive for $commit does not contain src/main.ts"
      return 1
    fi
    printf '%s\n' "$expected_sha" >"$unpacked/.superman-source-sha256"
    chmod -R a+rX,go-w "$unpacked"

    if ! ensure_install_dir "$SUPERMAN_INSTALL_ROOT"; then
      log "ERROR: could not create $SUPERMAN_INSTALL_ROOT"
      return 1
    fi
    if ! assert_install_dir_protected "$(dirname "$SUPERMAN_INSTALL_ROOT")" "$SUPERMAN_INSTALL_ROOT" ||
      ! assert_install_dir_protected "$SUPERMAN_INSTALL_ROOT" "$tree_dir"; then
      if [ "${USER_MODE:-0}" = "1" ]; then
        log "ERROR: Superman root $SUPERMAN_INSTALL_ROOT (or its parent) failed user-mode directory checks"
      else
        log "ERROR: Superman root $SUPERMAN_INSTALL_ROOT (or its parent) is not root-protected"
      fi
      return 1
    fi
    staged_tree="${tree_dir}.new.$$"
    run_install_write rm -rf "$staged_tree" || true
    if ! run_install_write mv -f "$unpacked" "$staged_tree"; then
      log "ERROR: could not stage Superman source tree to $staged_tree"
      run_install_write rm -rf "$staged_tree" || true
      return 1
    fi
    if [ "${USER_MODE:-0}" = "1" ]; then
      if ! chmod -R u+rwX,go+rX,go-w "$staged_tree"; then
        log "ERROR: could not set permissions on $staged_tree"
        rm -rf "$staged_tree" || true
        return 1
      fi
    else
      owner_spec="$(root_owner_spec)"
      if ! run_privileged chmod -R a+rX,go-w "$staged_tree" ||
        ! run_privileged chown -R "$owner_spec" "$staged_tree"; then
        log "ERROR: could not set permissions/ownership on $staged_tree"
        run_privileged rm -rf "$staged_tree" || true
        return 1
      fi
    fi
    old_tree="${tree_dir}.old.$$"
    if [ -e "$tree_dir" ] || [ -L "$tree_dir" ]; then
      run_install_write mv -f "$tree_dir" "$old_tree" || {
        run_install_write rm -rf "$staged_tree" || true
        return 1
      }
    fi
    if ! run_install_write mv -f "$staged_tree" "$tree_dir"; then
      log "ERROR: could not move $staged_tree into $tree_dir"
      if [ -e "$old_tree" ]; then
        run_install_write mv -f "$old_tree" "$tree_dir" || true
      fi
      run_install_write rm -rf "$staged_tree" || true
      return 1
    fi
    run_install_write rm -rf "$old_tree" || true
    log "verified: Superman ${commit} matches sha256 $expected_sha"
  fi

  install_dir="$(dirname "$SUPERMAN_INSTALL_PATH")"
  if ! ensure_install_dir "$install_dir"; then
    log "ERROR: could not create $install_dir"
    return 1
  fi
  if ! assert_install_dir_protected "$install_dir" "$SUPERMAN_INSTALL_PATH"; then
    if [ "${USER_MODE:-0}" = "1" ]; then
      log "ERROR: Superman launcher was not installed into a user-protected directory"
    else
      log "ERROR: Superman launcher was not installed into a root-protected directory"
    fi
    return 1
  fi
  staged_bin="${SUPERMAN_INSTALL_PATH}.new.$$"
  if ! run_install_write install -m 0755 "$launcher_file" "$staged_bin"; then
    log "ERROR: could not stage superman launcher to $staged_bin"
    run_install_write rm -f "$staged_bin" || true
    return 1
  fi
  if ! run_install_write mv -f "$staged_bin" "$SUPERMAN_INSTALL_PATH"; then
    log "ERROR: could not install superman launcher to $SUPERMAN_INSTALL_PATH"
    run_install_write rm -f "$staged_bin" || true
    return 1
  fi
}

ensure_superman() {
  local commit repo expected_sha tree_dir tmpdir launcher_file expected_launcher_sha actual_launcher_sha
  local previous_exit_trap

  if ! commit="$(superman_commit)"; then
    exit 1
  fi
  if ! repo="$(superman_repo_slug)"; then
    exit 1
  fi
  if ! expected_sha="$(superman_expected_source_sha256 "$commit")"; then
    exit 1
  fi
  if ! assert_host_install_path_on_job_path "$SUPERMAN_INSTALL_PATH" "superman"; then
    exit 1
  fi

  tree_dir="${SUPERMAN_INSTALL_ROOT}/superman-${commit}"
  tmpdir="$(mktemp -d)"
  previous_exit_trap="$(trap -p EXIT)"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmpdir'" EXIT

  launcher_file="$tmpdir/superman-launcher"
  render_superman_launcher "$tree_dir/src/main.ts" "$DENO_INSTALL_PATH" >"$launcher_file"
  chmod 0755 "$launcher_file"
  expected_launcher_sha="$(file_sha256 "$launcher_file" || true)"

  if { [ -e "$SUPERMAN_INSTALL_PATH" ] || [ -L "$SUPERMAN_INSTALL_PATH" ]; } &&
    [ -d "$SUPERMAN_INSTALL_ROOT" ]; then
    if ! assert_install_dir_protected "$(dirname "$SUPERMAN_INSTALL_PATH")" "$SUPERMAN_INSTALL_PATH" ||
      ! assert_install_dir_protected "$(dirname "$SUPERMAN_INSTALL_ROOT")" "$SUPERMAN_INSTALL_ROOT" ||
      ! assert_install_dir_protected "$SUPERMAN_INSTALL_ROOT" "$tree_dir"; then
      rm -rf "$tmpdir" || true
      restore_exit_trap "$previous_exit_trap"
      exit 1
    fi
    actual_launcher_sha=""
    if [ ! -L "$SUPERMAN_INSTALL_PATH" ] && [ -f "$SUPERMAN_INSTALL_PATH" ]; then
      actual_launcher_sha="$(file_sha256 "$SUPERMAN_INSTALL_PATH" || true)"
    fi
    if [ -n "$expected_launcher_sha" ] && [ "$actual_launcher_sha" = "$expected_launcher_sha" ] &&
      superman_tree_matches_pin "$tree_dir" "$expected_sha"; then
      rm -rf "$tmpdir" || true
      restore_exit_trap "$previous_exit_trap"
      log "superman (${commit:0:12}) already present at $SUPERMAN_INSTALL_PATH"
      if ! repair_host_binary "$SUPERMAN_INSTALL_PATH"; then
        exit 1
      fi
      return
    fi
    log "replacing superman at $SUPERMAN_INSTALL_PATH (updating to pinned commit ${commit:0:12})"
  else
    log "installing superman (${commit:0:12}) to $SUPERMAN_INSTALL_PATH"
  fi

  if ! install_superman_release "$tmpdir" "$repo" "$commit" "$expected_sha" "$tree_dir" "$launcher_file"; then
    rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
    restore_exit_trap "$previous_exit_trap"
    exit 1
  fi
  rm -rf "$tmpdir" || log "WARN: could not remove $tmpdir"
  restore_exit_trap "$previous_exit_trap"
  if ! repair_host_binary "$SUPERMAN_INSTALL_PATH"; then
    exit 1
  fi
  log "superman (${commit:0:12}) installed to $SUPERMAN_INSTALL_PATH"
}

is_configured_runner_home() {
  local runner_dir="$1"
  [ -e "$runner_dir/.env" ] || [ -L "$runner_dir/.env" ] ||
    [ -f "$runner_dir/.path" ] || [ -f "$runner_dir/.runner" ] ||
    [ -f "$runner_dir/run.sh" ] || [ -f "$runner_dir/config.sh" ]
}
# Fail closed when an explicit RUNNER_HOMES entry does not exist or is
# not a configured runner home.
#
# runner_home_dirs silently drops a knob entry that is not a directory, and
# the .env loop below skips any home that is not configured — so a typo
# in RUNNER_HOMES used to leave ensure_superman_env_in_runner and
# verify_runner_superman_env reporting success after updating ZERO .env files
# (issue #116: the mini containers' runner home is /home/runner itself, and
# a RUNNER_HOMES pointing at the non-existent
# /home/runner/actions-runner did exactly nothing). The check runs in the
# parent process, before any consumer enumerates the homes: runner_home_dirs
# is called from subshells whose exit would only end the subshell.
check_runner_homes_fail_closed() {
  [ -n "${RUNNER_HOMES:-}" ] || return 0
  local entry entry_owner invoking_user
  local -a knob_entries=()
  invoking_user="$(id -un)"
  read -r -a knob_entries <<<"$RUNNER_HOMES" || true
  for entry in "${knob_entries[@]:-}"; do
    [ -n "$entry" ] || continue
    if [ ! -d "$entry" ]; then
      log "ERROR: RUNNER_HOMES names $entry, which does not exist"
      log "ERROR: an explicit runner home has to exist on this host"
      log "ERROR: the provisioning refuses to report success after touching zero .env files"
      exit 1
    fi
    if ! is_configured_runner_home "$entry"; then
      log "ERROR: RUNNER_HOMES names $entry, which is not a configured runner home"
      log "ERROR: a runner home carries .env, .path, .runner, run.sh or config.sh"
      exit 1
    fi
    if [ "${USER_MODE:-0}" = "1" ]; then
      entry_owner="$(dir_owner "$entry")"
      if [ -z "$entry_owner" ] || [ "$entry_owner" != "$invoking_user" ]; then
        log "ERROR: RUNNER_HOMES names $entry (owned by ${entry_owner:-unknown}), but --user-mode runs without sudo as $invoking_user"
        exit 1
      fi
    fi
  done
  return 0
}

# Atomically maintain the doctor-prerequisite env keys — SUPERMAN_DENO_BIN
# and ARCHGATE_BIN — in each runner home's .env file as the runner home's
# owner, preserving existing .env permissions (default 0600), repairing
# wrong-owner .env files to the runner home owner, and scrubbing any
# SUPERMAN_APP_KEY_PATH entry without printing its value (CI jobs must carry
# no secrets; Superman ticket 185 fails closed when SUPERMAN_APP_KEY_PATH is
# present in GITHUB_ACTIONS=true). ARCHGATE_BIN rides along so the gate
# suites that assert it (`ARCHGATE_BIN must name the reviewed native
# Archgate binary`) see it in every job the runner starts.
#
# Inspection and rewriting run inside `as_user "$owner"` so a 0600 .env owned
# by the runner user is readable even when provisioning is invoked by a
# separate operator account escalating via sudo.
ensure_superman_env_in_runner() {
  local runner_dir env_file owner owner_group env_owner mode raw_mode outcome="" status
  while IFS= read -r runner_dir; do
    [ -n "$runner_dir" ] || continue
    is_configured_runner_home "$runner_dir" || continue
    env_file="$runner_dir/.env"
    if [ -L "$env_file" ]; then
      log "ERROR: refusing to follow symlinked runner env file $env_file"
      exit 1
    fi

    owner="$(dir_owner "$runner_dir")"
    if [ -z "$owner" ]; then
      log "WARN: cannot determine the owner of $runner_dir; leaving $env_file untouched"
      continue
    fi

    mode="600"
    if [ -f "$env_file" ]; then
      raw_mode="$(path_mode "$env_file" || true)"
      if [ -n "$raw_mode" ]; then
        mode="${raw_mode: -3}"
      fi
      env_owner="$(path_owner "$env_file" || true)"
      if [ -n "$env_owner" ] && [ "$env_owner" != "$owner" ]; then
        if [ "${USER_MODE:-0}" = "1" ]; then
          log "ERROR: $env_file is owned by $env_owner (expected $owner); --user-mode runs without sudo and cannot chown it"
          exit 1
        fi
        owner_group="$(id -gn "$owner" 2>/dev/null || printf '%s' "$owner")"
        if ! run_privileged chown "${owner}:${owner_group}" "$env_file"; then
          log "ERROR: could not repair ownership of $env_file to ${owner}:${owner_group}"
          exit 1
        fi
        log "repaired ownership of $env_file to ${owner}:${owner_group}"
      fi
    fi

    status=0
    # shellcheck disable=SC2016
    outcome="$(as_user "$owner" sh -c '
        set -eu
        deno_val="$1"
        archgate_val="$2"
        env_path="$3"
        runner_home="$4"
        target_mode="$5"

        if [ -L "$env_path" ]; then
          exit 3
        fi

        parse_key() {
          trimmed="${1#"${1%%[![:space:]]*}"}"
          case "$trimmed" in
            "" | "#"*) return 1 ;;
            *=*)
              lhs="${trimmed%%=*}"
              case "$lhs" in
                export[[:space:]]*)
                  lhs="${lhs#export}"
                  lhs="${lhs#"${lhs%%[![:space:]]*}"}"
                  ;;
              esac
              while :; do
                case "$lhs" in
                  *[[:space:]]) lhs="${lhs%[[:space:]]}" ;;
                  *) break ;;
                esac
              done
              [ -n "$lhs" ] || return 1
              printf "%s" "$lhs"
              return 0
              ;;
            *) return 1 ;;
          esac
        }

        saw_app_key=0
        deno_count=0
        exact_deno=0
        archgate_count=0
        exact_archgate=0
        if [ -f "$env_path" ]; then
          while IFS= read -r line || [ -n "$line" ]; do
            if key="$(parse_key "$line")"; then
              if [ "$key" = "SUPERMAN_APP_KEY_PATH" ]; then
                saw_app_key=1
              elif [ "$key" = "SUPERMAN_DENO_BIN" ]; then
                deno_count=$((deno_count + 1))
                if [ "$line" = "SUPERMAN_DENO_BIN=$deno_val" ]; then
                  exact_deno=1
                fi
              elif [ "$key" = "ARCHGATE_BIN" ]; then
                archgate_count=$((archgate_count + 1))
                if [ "$line" = "ARCHGATE_BIN=$archgate_val" ]; then
                  exact_archgate=1
                fi
              fi
            fi
          done < "$env_path"

          if [ "$saw_app_key" -eq 0 ] && [ "$deno_count" -eq 1 ] && [ "$exact_deno" -eq 1 ] &&
            [ "$archgate_count" -eq 1 ] && [ "$exact_archgate" -eq 1 ]; then
            printf "unchanged"
            exit 0
          fi
        fi

        umask 077
        tmp_file="$(mktemp "$runner_home/.env.provision.XXXXXX")"
        cleanup_tmp() { rm -f -- "$tmp_file" 2>/dev/null || true; }
        trap cleanup_tmp EXIT

        wrote_deno=0
        wrote_archgate=0
        if [ -f "$env_path" ]; then
          while IFS= read -r line || [ -n "$line" ]; do
            if key="$(parse_key "$line")"; then
              case "$key" in
                SUPERMAN_APP_KEY_PATH)
                  continue
                  ;;
                SUPERMAN_DENO_BIN)
                  if [ "$wrote_deno" -eq 0 ]; then
                    printf "SUPERMAN_DENO_BIN=%s\n" "$deno_val" >> "$tmp_file"
                    wrote_deno=1
                  fi
                  continue
                  ;;
                ARCHGATE_BIN)
                  if [ "$wrote_archgate" -eq 0 ]; then
                    printf "ARCHGATE_BIN=%s\n" "$archgate_val" >> "$tmp_file"
                    wrote_archgate=1
                  fi
                  continue
                  ;;
              esac
            fi
            printf "%s\n" "$line" >> "$tmp_file"
          done < "$env_path"
        fi
        if [ "$wrote_deno" -eq 0 ]; then
          printf "SUPERMAN_DENO_BIN=%s\n" "$deno_val" >> "$tmp_file"
        fi
        if [ "$wrote_archgate" -eq 0 ]; then
          printf "ARCHGATE_BIN=%s\n" "$archgate_val" >> "$tmp_file"
        fi
        chmod "0${target_mode#0}" "$tmp_file"
        mv -f -- "$tmp_file" "$env_path"
        trap - EXIT
        if [ "$saw_app_key" -eq 1 ]; then
          printf "updated_removed_app_key"
        else
          printf "updated"
        fi
      ' sh "$DENO_INSTALL_PATH" "$ARCHGATE_INSTALL_PATH" "$env_file" "$runner_dir" "$mode")" || status=$?
    if [ "$status" -ne 0 ]; then
      log "ERROR: could not atomically update $env_file as $owner"
      exit 1
    fi
    case "$outcome" in
      unchanged) ;;
      updated_removed_app_key)
        log "WARN: removing SUPERMAN_APP_KEY_PATH from $env_file (CI jobs must carry no secrets)"
        log "updated $env_file (set SUPERMAN_DENO_BIN=$DENO_INSTALL_PATH, ARCHGATE_BIN=$ARCHGATE_INSTALL_PATH)"
        ;;
      updated)
        log "updated $env_file (set SUPERMAN_DENO_BIN=$DENO_INSTALL_PATH, ARCHGATE_BIN=$ARCHGATE_INSTALL_PATH)"
        ;;
    esac
  done < <(runner_home_dirs)
}

verify_binary_for_every_user() {
  local bin_path="$1" tool_name="$2" bin_dir
  bin_dir="$(dirname "$bin_path")"
  if ! world_executable "$bin_path"; then
    log "ERROR: $bin_path is not executable by every user on this host"
    log "ERROR: jobs that call '$tool_name' would fail with '$tool_name: not found'"
    exit 1
  fi
  if ! world_executable "$bin_dir"; then
    log "ERROR: $bin_dir is not traversable by every user on this host"
    log "ERROR: jobs that call '$tool_name' would fail with '$tool_name: not found'"
    exit 1
  fi
  log "verified: $bin_path is executable by every user on this host"
}

verify_runner_superman_env() {
  local runner_dir env_file owner env_owner status
  while IFS= read -r runner_dir; do
    [ -n "$runner_dir" ] || continue
    is_configured_runner_home "$runner_dir" || continue
    env_file="$runner_dir/.env"
    if [ -L "$env_file" ] || [ ! -f "$env_file" ]; then
      log "ERROR: $env_file is missing or not a regular file"
      exit 1
    fi
    owner="$(dir_owner "$runner_dir")"
    if [ -z "$owner" ]; then
      log "ERROR: cannot determine the owner of $runner_dir to verify $env_file"
      exit 1
    fi
    env_owner="$(path_owner "$env_file" || true)"
    if [ -n "$env_owner" ] && [ "$env_owner" != "$owner" ]; then
      log "ERROR: $env_file is owned by $env_owner, expected runner home owner $owner"
      exit 1
    fi
    status=0
    # shellcheck disable=SC2016
    as_user "$owner" sh -c '
        set -eu
        deno_val="$1"
        archgate_val="$2"
        env_path="$3"
        [ ! -L "$env_path" ] && [ -f "$env_path" ] || exit 10

        parse_key() {
          trimmed="${1#"${1%%[![:space:]]*}"}"
          case "$trimmed" in
            "" | "#"*) return 1 ;;
            *=*)
              lhs="${trimmed%%=*}"
              case "$lhs" in
                export[[:space:]]*)
                  lhs="${lhs#export}"
                  lhs="${lhs#"${lhs%%[![:space:]]*}"}"
                  ;;
              esac
              while :; do
                case "$lhs" in
                  *[[:space:]]) lhs="${lhs%[[:space:]]}" ;;
                  *) break ;;
                esac
              done
              [ -n "$lhs" ] || return 1
              printf "%s" "$lhs"
              return 0
              ;;
            *) return 1 ;;
          esac
        }

        deno_count=0
        exact_deno=0
        archgate_count=0
        exact_archgate=0
        saw_app_key=0
        while IFS= read -r line || [ -n "$line" ]; do
          if key="$(parse_key "$line")"; then
            if [ "$key" = "SUPERMAN_APP_KEY_PATH" ]; then
              saw_app_key=1
            elif [ "$key" = "SUPERMAN_DENO_BIN" ]; then
              deno_count=$((deno_count + 1))
              if [ "$line" = "SUPERMAN_DENO_BIN=$deno_val" ]; then
                exact_deno=1
              fi
            elif [ "$key" = "ARCHGATE_BIN" ]; then
              archgate_count=$((archgate_count + 1))
              if [ "$line" = "ARCHGATE_BIN=$archgate_val" ]; then
                exact_archgate=1
              fi
            fi
          fi
        done < "$env_path"
        if [ "$saw_app_key" -ne 0 ]; then
          exit 11
        fi
        if [ "$deno_count" -ne 1 ] || [ "$exact_deno" -ne 1 ] ||
          [ "$archgate_count" -ne 1 ] || [ "$exact_archgate" -ne 1 ]; then
          exit 12
        fi
      ' sh "$DENO_INSTALL_PATH" "$ARCHGATE_INSTALL_PATH" "$env_file" || status=$?
    case "$status" in
      0) ;;
      2)
        log "ERROR: could not switch to $owner to verify $env_file"
        exit 1
        ;;
      11)
        log "ERROR: $env_file still defines SUPERMAN_APP_KEY_PATH; CI jobs must carry no secrets"
        exit 1
        ;;
      *)
        log "ERROR: $env_file is unreadable by $owner or does not record a single canonical SUPERMAN_DENO_BIN=$DENO_INSTALL_PATH and ARCHGATE_BIN=$ARCHGATE_INSTALL_PATH"
        exit 1
        ;;
    esac
  done < <(runner_home_dirs)
}

verify_deno_runnable() {
  local expected_version resolved owners user status checked=0 out active_path path_desc
  expected_version="$(deno_version)" || exit 1
  if ! assert_host_install_path_on_job_path "$DENO_INSTALL_PATH" "deno"; then
    exit 1
  fi
  if [ "${USER_MODE:-0}" = "1" ]; then
    if ! verify_user_mode_binary "$DENO_INSTALL_PATH" "deno"; then
      exit 1
    fi
    if ! verify_user_mode_runner_path "$(dirname "$DENO_INSTALL_PATH")" "deno" "$DENO_INSTALL_PATH"; then
      exit 1
    fi
    active_path="$(effective_job_path)"
    path_desc="the user-mode job PATH"
  else
    active_path="$DEFAULT_JOB_PATH"
    path_desc="the default job PATH"
  fi
  if ! resolved="$(job_path_binary "deno")"; then
    log "ERROR: no deno on $path_desc"
    exit 1
  fi
  if [ "$resolved" != "$DENO_INSTALL_PATH" ]; then
    log "ERROR: $path_desc resolves deno to $resolved, not to $DENO_INSTALL_PATH"
    exit 1
  fi

  owners="$(runner_home_owners)"
  while IFS= read -r user; do
    [ -n "$user" ] || continue
    if [ "$(id -u "$user" 2>/dev/null || true)" = "0" ]; then
      log "WARN: a runner home is owned by root ($user) — that home was skipped"
      continue
    fi
    checked=1
    status=0
    out="$(as_user "$user" env PATH="$active_path" deno --version 2>&1)" || status=$?
    if [ "$status" = "2" ]; then
      log "ERROR: could not verify that $user can run deno (user switch failed)"
      exit 1
    elif [ "$status" != "0" ]; then
      log "ERROR: $user cannot run deno on $path_desc"
      exit 1
    fi
    case "$out" in
      "deno ${expected_version}"*)
        log "verified: $user can run deno ${expected_version} on $path_desc"
        ;;
      *)
        log "ERROR: deno on $path_desc reported unexpected version (want ${expected_version})"
        exit 1
        ;;
    esac
  done <<<"$owners"

  if [ "$checked" = "0" ]; then
    if [ ! -x "$DENO_INSTALL_PATH" ]; then
      log "ERROR: $DENO_INSTALL_PATH is not executable"
      exit 1
    fi
    if [ "${USER_MODE:-0}" = "1" ]; then
      status=0
      out="$(env PATH="$active_path" deno --version 2>&1)" || status=$?
      if [ "$status" != "0" ]; then
        log "ERROR: $(id -un) cannot run deno on $path_desc"
        exit 1
      fi
      case "$out" in
        "deno ${expected_version}"*)
          log "verified: $(id -un) can run deno ${expected_version} on $path_desc"
          ;;
        *)
          log "ERROR: deno on $path_desc reported unexpected version (want ${expected_version})"
          exit 1
          ;;
      esac
    else
      verify_binary_for_every_user "$DENO_INSTALL_PATH" "deno"
    fi
  fi
}

verify_superman_runnable() {
  local commit tree_dir resolved owners user status checked=0 active_path path_desc
  commit="$(superman_commit)" || exit 1
  tree_dir="${SUPERMAN_INSTALL_ROOT}/superman-${commit}"
  if ! assert_host_install_path_on_job_path "$SUPERMAN_INSTALL_PATH" "superman"; then
    exit 1
  fi
  if [ "${USER_MODE:-0}" = "1" ]; then
    if ! verify_user_mode_binary "$SUPERMAN_INSTALL_PATH" "superman"; then
      exit 1
    fi
    if ! verify_user_mode_superman_tree "$tree_dir"; then
      exit 1
    fi
    if ! verify_user_mode_runner_path "$(dirname "$SUPERMAN_INSTALL_PATH")" "superman" "$SUPERMAN_INSTALL_PATH"; then
      exit 1
    fi
    active_path="$(effective_job_path)"
    path_desc="the user-mode job PATH"
  else
    active_path="$DEFAULT_JOB_PATH"
    path_desc="the default job PATH"
  fi
  if ! resolved="$(job_path_binary "superman")"; then
    log "ERROR: no superman on $path_desc"
    exit 1
  fi
  if [ "$resolved" != "$SUPERMAN_INSTALL_PATH" ]; then
    log "ERROR: $path_desc resolves superman to $resolved, not to $SUPERMAN_INSTALL_PATH"
    exit 1
  fi

  owners="$(runner_home_owners)"
  while IFS= read -r user; do
    [ -n "$user" ] || continue
    if [ "$(id -u "$user" 2>/dev/null || true)" = "0" ]; then
      log "WARN: a runner home is owned by root ($user) — that home was skipped"
      continue
    fi
    checked=1
    status=0
    as_user "$user" env PATH="$active_path" SUPERMAN_DENO_BIN="$DENO_INSTALL_PATH" \
      superman --version >/dev/null 2>&1 || status=$?
    if [ "$status" = "2" ]; then
      log "ERROR: could not verify that $user can run superman (user switch failed)"
      exit 1
    elif [ "$status" != "0" ]; then
      log "ERROR: $user cannot run superman on $path_desc"
      exit 1
    fi
    log "verified: $user can run superman on $path_desc"
  done <<<"$owners"

  if [ "$checked" = "0" ]; then
    if [ ! -x "$SUPERMAN_INSTALL_PATH" ]; then
      log "ERROR: $SUPERMAN_INSTALL_PATH is not executable"
      exit 1
    fi
    if [ "${USER_MODE:-0}" = "1" ]; then
      status=0
      env PATH="$active_path" SUPERMAN_DENO_BIN="$DENO_INSTALL_PATH" \
        superman --version >/dev/null 2>&1 || status=$?
      if [ "$status" != "0" ]; then
        log "ERROR: $(id -un) cannot run superman on $path_desc"
        exit 1
      fi
      log "verified: $(id -un) can run superman on $path_desc"
    else
      verify_binary_for_every_user "$SUPERMAN_INSTALL_PATH" "superman"
      if ! world_executable "$SUPERMAN_INSTALL_ROOT" ||
        ! world_executable "$tree_dir" ||
        ! world_executable "$tree_dir/src" ||
        ! world_readable "$tree_dir/src/main.ts"; then
        log "ERROR: $tree_dir/src/main.ts is not readable by every user on this host"
        exit 1
      fi
    fi
  fi
  verify_runner_superman_env
}

verify_archgate_runnable() {
  local resolved owners user status checked=0 out expected_version active_path path_desc
  expected_version="$(archgate_version)" || exit 1
  if ! assert_host_install_path_on_job_path "$ARCHGATE_INSTALL_PATH" "archgate"; then
    exit 1
  fi
  if [ "${USER_MODE:-0}" = "1" ]; then
    if ! verify_user_mode_binary "$ARCHGATE_INSTALL_PATH" "archgate"; then
      exit 1
    fi
    if ! verify_user_mode_runner_path "$(dirname "$ARCHGATE_INSTALL_PATH")" "archgate" "$ARCHGATE_INSTALL_PATH"; then
      exit 1
    fi
    active_path="$(effective_job_path)"
    path_desc="the user-mode job PATH"
  else
    active_path="$DEFAULT_JOB_PATH"
    path_desc="the default job PATH"
  fi
  if ! resolved="$(job_path_binary "archgate")"; then
    log "ERROR: no archgate on $path_desc"
    exit 1
  fi
  if [ "$resolved" != "$ARCHGATE_INSTALL_PATH" ]; then
    log "ERROR: $path_desc resolves archgate to $resolved, not to $ARCHGATE_INSTALL_PATH"
    exit 1
  fi

  owners="$(runner_home_owners)"
  while IFS= read -r user; do
    [ -n "$user" ] || continue
    if [ "$(id -u "$user" 2>/dev/null || true)" = "0" ]; then
      log "WARN: a runner home is owned by root ($user) — that home was skipped"
      continue
    fi
    checked=1
    status=0
    out="$(as_user "$user" env PATH="$active_path" archgate --version 2>&1)" || status=$?
    if [ "$status" = "2" ]; then
      log "ERROR: could not verify that $user can run archgate (user switch failed)"
      exit 1
    elif [ "$status" != "0" ]; then
      log "ERROR: $user cannot run archgate on $path_desc"
      exit 1
    fi
    case "$out" in
      *"$expected_version"*)
        log "verified: $user can run archgate on $path_desc"
        ;;
      *)
        log "ERROR: archgate on $path_desc reported unexpected output (want ${expected_version})"
        exit 1
        ;;
    esac
  done <<<"$owners"

  if [ "$checked" = "0" ]; then
    if [ ! -x "$ARCHGATE_INSTALL_PATH" ]; then
      log "ERROR: $ARCHGATE_INSTALL_PATH is not executable"
      exit 1
    fi
    if [ "${USER_MODE:-0}" = "1" ]; then
      status=0
      out="$(env PATH="$active_path" archgate --version 2>&1)" || status=$?
      if [ "$status" != "0" ]; then
        log "ERROR: $(id -un) cannot run archgate on $path_desc"
        exit 1
      fi
      case "$out" in
        *"$expected_version"*)
          log "verified: $(id -un) can run archgate on $path_desc"
          ;;
        *)
          log "ERROR: archgate on $path_desc reported unexpected output (want ${expected_version})"
          exit 1
          ;;
      esac
    else
      verify_binary_for_every_user "$ARCHGATE_INSTALL_PATH" "archgate"
    fi
  fi
}

# Read-only Node major check for Linux --doctor-prereqs-only targets
# (such as r3dlex-linux-arm64-mini-*). Minimal containers may lack xz
# and apt-get (and Node's built-in node:zlib has no LZMA decoder for
# the official .tar.xz archive), so doctor mode does not unpack Node,
# but it surfaces a missing or non-26 Node on the default job PATH
# during rollout instead of staying silent.
check_doctor_node_major_linux() {
  [ "$uname_s" = "Linux" ] || return 0
  local version expected_major resolved="" major=""
  version="$(node_version 2>/dev/null)" || return 0
  expected_major="${version%%.*}"
  if ! resolved="$(job_path_binary node)"; then
    log "WARN: no node on the default job PATH (--doctor-prereqs-only does not install Node; superman doctor expects major ${expected_major})"
    return 0
  fi
  major="$(node_binary_major "$resolved")" || major=""
  if [ "$major" = "$expected_major" ]; then
    log "verified: node $("$resolved" --version) on the default job PATH matches major ${expected_major}"
  else
    log "WARN: node at $resolved reports major ${major:-unknown} (superman doctor expects major ${expected_major}; run full provisioning or rebuild the container image)"
  fi
}

main() {
  parse_args "$@"
  configure_user_mode

  # An explicit RUNNER_HOMES entry that does not exist or is not a
  # configured runner home fails BEFORE anything is written: the .env
  # loop below would otherwise report success after touching zero
  # files. Applies to both modes.
  check_runner_homes_fail_closed

  if [ "$DOCTOR_PREREQS_ONLY" = "1" ]; then
    case "$uname_s" in
      Linux | Darwin) ;;
      *)
        log "ERROR: unsupported OS '$uname_s' (expected Linux or Darwin)"
        exit 1
        ;;
    esac
    ensure_deno
    ensure_superman
    ensure_archgate
    ensure_superman_env_in_runner
    ensure_user_path_in_runner
    verify_deno_runnable
    verify_superman_runnable
    verify_archgate_runnable
    check_doctor_node_major_linux
    log "doctor prerequisites provisioning complete (deno, SUPERMAN_DENO_BIN, archgate, ARCHGATE_BIN, superman on PATH)"
    return
  fi

  # The tool dirs are resolved once, up front: every install and every
  # PATH update below works with the same account and the same home.
  resolve_tool_dirs

  case "$uname_s" in
    Linux)
      run_privileged apt-get update -y
      ensure_node_linux
      ensure_pnpm
      ensure_pipx_linux
      # The gh install checks the directory that holds it before it
      # writes the binary into it, and again when the gh is already
      # there: the gh has to be out of the reach of the runner user —
      # not only the binary, the directory that holds it.
      ensure_gh_linux
      ;;
    Darwin)
      ensure_node_macos
      ensure_pnpm
      ensure_pipx_macos
      ensure_gh_macos
      ;;
    *)
      log "ERROR: unsupported OS '$uname_s' (expected Linux or Darwin)"
      exit 1
      ;;
  esac

  ensure_deno
  ensure_superman

  ensure_uv
  ensure_bun
  ensure_archgate

  ensure_user_path_in_shell_rc
  ensure_user_path_in_runner
  ensure_superman_env_in_runner

  verify_gh_runnable
  verify_deno_runnable
  verify_superman_runnable
  verify_archgate_runnable

  log "host provisioning complete (node 26, pnpm, deno, superman, archgate, ARCHGATE_BIN, uv, bun, gh on PATH)"
}

# Run the provisioning when the script is executed (directly or piped via
# stdin, where BASH_SOURCE is unset under `set -u`). When it is sourced —
# the tests do that to exercise the individual installers in isolation —
# BASH_SOURCE[0] is non-empty and differs from $0, so nothing runs on its own.
if [ -z "${BASH_SOURCE[0]:-}" ] || [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
