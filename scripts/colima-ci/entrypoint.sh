#!/usr/bin/env bash
set -euo pipefail

cd /home/runner/actions-runner

# Self-update normally swaps bin.<old> -> bin and can leave no top-level bin
# if interrupted; recover the newest versioned binary tree if that happened.
if [[ ! -e bin ]]; then
  newest=$(ls -1d bin.* 2>/dev/null | sort -V | tail -1 || true)
  if [[ -n "$newest" && -x "$newest/Runner.Listener" ]]; then
    ln -s "$newest" bin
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

exec ./run.sh
