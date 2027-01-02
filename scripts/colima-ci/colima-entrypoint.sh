#!/usr/bin/env bash
# Wrapper entrypoint for Colima x64 runner containers (scripts/colima-ci/Dockerfile).
#
# Keeps scripts/colima-ci/entrypoint.sh byte-identical to
# scripts/ci-images/shared/entrypoint.sh (ARCH-007) while sanitizing persistent
# <name>-runner volumes reused across `provision-colima-ci.sh --recreate`:
#   - unsets SUPERMAN_APP_KEY_PATH in the container environment;
#   - before launching run.sh (non --register-only startup), refuses a symlinked
#     runner .env file, strips any SUPERMAN_APP_KEY_PATH assignment (across
#     leading whitespace, optional `export`, and whitespace around `=`) without
#     printing its value, and ensures SUPERMAN_DENO_BIN and ARCHGATE_BIN are
#     recorded atomically while preserving existing .env permissions
#     (default 0600).
set -euo pipefail

unset SUPERMAN_APP_KEY_PATH

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

extract_env_key() {
  local line="$1" trimmed lhs
  trimmed="${line#"${line%%[![:space:]]*}"}"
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
      [[ -n "$lhs" ]] || return 1
      printf '%s' "$lhs"
      return 0
      ;;
    *) return 1 ;;
  esac
}

file_octal_mode() {
  local file="$1" mode=""
  mode="$(stat -c '%a' "$file" 2>/dev/null || true)"
  if [[ -z "$mode" ]]; then
    mode="$(stat -f '%Lp' "$file" 2>/dev/null || true)"
  fi
  if [[ -n "$mode" ]]; then
    printf '%s' "${mode: -3}"
    return 0
  fi
  return 1
}

sanitize_runner_env() {
  local runner_root="${RUNNER_ROOT:-/home/runner/actions-runner}"
  local deno_bin="${SUPERMAN_DENO_BIN:-/usr/local/bin/deno}"
  local archgate_bin="${ARCHGATE_BIN:-/usr/local/bin/archgate}"
  local env_file="$runner_root/.env"
  local mode="600" tmp_file line key
  local saw_app_key=0 deno_count=0 exact_deno=0 archgate_count=0 exact_archgate=0
  local wrote_deno=0 wrote_archgate=0

  [[ -d "$runner_root" ]] || return 0
  if [[ -L "$env_file" ]]; then
    echo "error: refusing to follow symlinked runner .env at $env_file" >&2
    exit 1
  fi

  if [[ -f "$env_file" ]]; then
    mode="$(file_octal_mode "$env_file" || printf '600')"
    while IFS= read -r line || [[ -n "$line" ]]; do
      if key="$(extract_env_key "$line")"; then
        if [[ "$key" == "SUPERMAN_APP_KEY_PATH" ]]; then
          saw_app_key=1
        elif [[ "$key" == "SUPERMAN_DENO_BIN" ]]; then
          deno_count=$((deno_count + 1))
          if [[ "$line" == "SUPERMAN_DENO_BIN=$deno_bin" ]]; then
            exact_deno=1
          fi
        elif [[ "$key" == "ARCHGATE_BIN" ]]; then
          archgate_count=$((archgate_count + 1))
          if [[ "$line" == "ARCHGATE_BIN=$archgate_bin" ]]; then
            exact_archgate=1
          fi
        fi
      fi
    done <"$env_file"

    if [[ "$saw_app_key" -eq 0 && "$deno_count" -eq 1 && "$exact_deno" -eq 1 &&
      "$archgate_count" -eq 1 && "$exact_archgate" -eq 1 ]]; then
      return 0
    fi
    if [[ "$saw_app_key" -eq 1 ]]; then
      echo "warning: removing SUPERMAN_APP_KEY_PATH from $env_file (CI jobs must carry no secrets)" >&2
    fi
  fi

  (
    umask 077
    tmp_file="$(mktemp "$runner_root/.env.colima.XXXXXX")"
    trap 'rm -f -- "$tmp_file"' EXIT
    if [[ -f "$env_file" ]]; then
      while IFS= read -r line || [[ -n "$line" ]]; do
        if key="$(extract_env_key "$line")"; then
          case "$key" in
            SUPERMAN_APP_KEY_PATH)
              continue
              ;;
            SUPERMAN_DENO_BIN)
              if [[ "$wrote_deno" -eq 0 ]]; then
                printf 'SUPERMAN_DENO_BIN=%s\n' "$deno_bin" >>"$tmp_file"
                wrote_deno=1
              fi
              continue
              ;;
            ARCHGATE_BIN)
              if [[ "$wrote_archgate" -eq 0 ]]; then
                printf 'ARCHGATE_BIN=%s\n' "$archgate_bin" >>"$tmp_file"
                wrote_archgate=1
              fi
              continue
              ;;
          esac
        fi
        printf '%s\n' "$line" >>"$tmp_file"
      done <"$env_file"
    fi
    if [[ "$wrote_deno" -eq 0 ]]; then
      printf 'SUPERMAN_DENO_BIN=%s\n' "$deno_bin" >>"$tmp_file"
    fi
    if [[ "$wrote_archgate" -eq 0 ]]; then
      printf 'ARCHGATE_BIN=%s\n' "$archgate_bin" >>"$tmp_file"
    fi
    chmod "0${mode#0}" "$tmp_file"
    mv -f -- "$tmp_file" "$env_file"
    trap - EXIT
  )
}

if [[ "$#" -eq 0 ]]; then
  sanitize_runner_env
fi

exec "$script_dir/entrypoint.sh" "$@"
