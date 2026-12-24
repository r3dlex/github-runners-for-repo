#!/usr/bin/env bash
set -euo pipefail

# RUNNER_ROOT is a seam for the sandbox tests; the image never sets it.
cd "${RUNNER_ROOT:-/home/runner/actions-runner}"

# Self-update normally swaps bin.<old> -> bin and can leave no top-level bin
# if interrupted; recover the newest versioned binary tree if that happened.
# -sfn because an interrupted swap can leave `bin` as a dangling symlink, and
# plain `ln -s` refuses to replace it — the container would crash-loop.
if [[ ! -e bin ]]; then
  # A glob, not ls: the names are version-sorted, and an unmatched glob
  # simply fails the -x test below.
  newest=$(printf '%s\n' bin.* | sort -V | tail -1)
  if [[ -n "$newest" && -x "$newest/Runner.Listener" ]]; then
    ln -sfn "$newest" bin
  fi
fi

if [[ ! -f .runner ]]; then
  : "${RUNNER_URL:?RUNNER_URL is required}"
  : "${RUNNER_TOKEN:?RUNNER_TOKEN is required}"
  : "${RUNNER_NAME:?RUNNER_NAME is required}"

  ./config.sh \
    --url "$RUNNER_URL" \
    --token "$RUNNER_TOKEN" \
    --name "$RUNNER_NAME" \
    --labels "${RUNNER_LABELS:-ubuntu-latest}" \
    --work "${RUNNER_WORKDIR:-_work}" \
    --unattended \
    --disableupdate \
    --replace
fi

# The runner hands its own process environment to every job it runs, and this
# is a public repo's fleet: a job must never be able to read the registration
# token and register a runner of its own to the org. config.sh is the only
# consumer, and Docker re-supplies the token from the container config on
# every start, so a failed registration still finds it on the next restart.
unset RUNNER_TOKEN

exec ./run.sh
