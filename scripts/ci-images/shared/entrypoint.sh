#!/usr/bin/env bash
set -euo pipefail

register_only=0
if [[ "${1:-}" == "--register-only" ]]; then
  register_only=1
  shift
fi
if [[ "$#" -ne 0 ]]; then
  echo "usage: entrypoint.sh [--register-only]" >&2
  exit 1
fi

if [[ -n "${CI_IMAGE_PROFILE+x}" ]]; then
  case "$CI_IMAGE_PROFILE" in
    base | node-deno | python | rust-go) ;;
    *)
      echo "error: unknown profile '$CI_IMAGE_PROFILE' in CI_IMAGE_PROFILE (expected base, node-deno, python, or rust-go)" >&2
      exit 1
      ;;
  esac
  profile_label="ci-image-$CI_IMAGE_PROFILE"
  if [[ -n "${RUNNER_LABELS+x}" ]]; then
    profile_selector_count=0
    IFS=',' read -r -a profile_label_tokens <<<"$RUNNER_LABELS"
    if [[ "${#profile_label_tokens[@]}" -gt 0 ]]; then
      for profile_label_token in "${profile_label_tokens[@]}"; do
        # Whitespace-padded selector lookalikes are near-misses, not unrelated
        # labels; never silently ignore them during routing validation.
        if [[ "$profile_label_token" =~ ^[[:space:]]*ci-image- ]]; then
          profile_selector_count=$((profile_selector_count + 1))
          if [[ "$profile_label_token" != "$profile_label" ]]; then
            echo "error: RUNNER_LABELS contains conflicting profile selector '$profile_label_token'; expected exactly '$profile_label' for CI_IMAGE_PROFILE=$CI_IMAGE_PROFILE" >&2
            exit 1
          fi
        fi
      done
    fi
    if [[ "$profile_selector_count" -ne 1 ]]; then
      echo "error: RUNNER_LABELS must contain exactly one ci-image-* selector, '$profile_label', when CI_IMAGE_PROFILE=$CI_IMAGE_PROFILE" >&2
      exit 1
    fi
  else
    RUNNER_LABELS="$profile_label"
  fi
fi

# RUNNER_ROOT is a seam for the sandbox tests; the image never sets it.
cd "${RUNNER_ROOT:-/home/runner/actions-runner}"

# Self-update normally swaps bin.<old> -> bin and can leave no top-level bin
# (or a dangling symlink) if interrupted; recover the highest working
# versioned binary tree without letting a stray bin.bak or partial bin.<newer>
# mask it. -sfn replaces a dangling symlink instead of refusing it.
if [[ ! -e bin ]]; then
  shopt -s nullglob
  candidates=(bin.*)
  shopt -u nullglob
  if [[ "${#candidates[@]}" -gt 0 ]]; then
    while IFS= read -r cand; do
      if [[ -n "$cand" && -x "$cand/Runner.Listener" ]]; then
        ln -sfn "$cand" bin
        break
      fi
    done < <(printf '%s\n' "${candidates[@]}" | sort -Vr)
  fi
fi

if [[ "$register_only" -eq 1 && -f .runner ]]; then
  unset RUNNER_TOKEN RUNNER_TOKEN_FILE
  exit 0
fi

if [[ ! -f .runner ]]; then
  runner_url="${RUNNER_URL:-}"
  if [[ -z "$runner_url" && -n "${RUNNER_ORG:-}" ]]; then
    runner_url="https://github.com/${RUNNER_ORG}"
  fi
  : "${runner_url:?RUNNER_URL (or RUNNER_ORG) is required}"
  : "${RUNNER_NAME:?RUNNER_NAME is required}"

  token=""
  if [[ -n "${RUNNER_TOKEN_FILE:-}" ]]; then
    [[ -r "$RUNNER_TOKEN_FILE" ]] || {
      echo "error: RUNNER_TOKEN_FILE is not readable: $RUNNER_TOKEN_FILE" >&2
      exit 1
    }
    IFS= read -r token <"$RUNNER_TOKEN_FILE" || true
  elif [[ "$register_only" -eq 1 && -z "${RUNNER_TOKEN:-}" && ! -t 0 ]]; then
    IFS= read -r token || true
  else
    token="${RUNNER_TOKEN:-}"
  fi
  token="${token%$'\r'}"
  if [[ -z "${token//[[:space:]]/}" ]]; then
    if [[ "$register_only" -eq 1 ]]; then
      echo "error: registration token is required via stdin, RUNNER_TOKEN_FILE, or RUNNER_TOKEN" >&2
    else
      echo "error: RUNNER_TOKEN (or RUNNER_TOKEN_FILE) is required for an unregistered runner; register first with --register-only" >&2
    fi
    exit 1
  fi

  unset RUNNER_TOKEN RUNNER_TOKEN_FILE

  # config.sh receives --token in this short-lived process's argv; stdin only
  # keeps the token out of the Docker CLI and long-lived container boundary.
  ./config.sh \
    --url "$runner_url" \
    --token "$token" \
    --name "$RUNNER_NAME" \
    --labels "${RUNNER_LABELS:-ubuntu-latest}" \
    --work "${RUNNER_WORKDIR:-_work}" \
    --unattended \
    --disableupdate \
    --replace

  unset token
fi

if [[ "$register_only" -eq 1 ]]; then
  unset RUNNER_TOKEN RUNNER_TOKEN_FILE
  exit 0
fi

# Defense-in-depth: the runner hands its own process environment to every job,
# and this is a public repo's fleet. Always clear token variables before exec.
unset token RUNNER_TOKEN RUNNER_TOKEN_FILE

exec ./run.sh
