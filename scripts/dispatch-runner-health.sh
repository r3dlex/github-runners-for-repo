#!/usr/bin/env bash
# dispatch-runner-health.sh — keep the fleet heartbeat on a ~15 min cadence.
#
# GitHub's `schedule` event is best-effort. On this repository the
# runner-health cron `7,22,37,52 * * * *` created only a handful of runs
# per day (issue #81 offset the minute; it did not restore the cadence).
# workflow_dispatch starts immediately, and the heartbeat jobs themselves
# stay self-hosted, so this dispatcher spends no GitHub-hosted minutes.
#
# Install as a host timer; never stop actions.runner.* services.
#
# Required env:
#   GH_TOKEN or GITHUB_TOKEN  token with actions:write on the repo
# Optional:
#   GITHUB_REPOSITORY         default r3dlex/github-runners-for-repo
#   RUNNER_HEALTH_REF         default main
#   RUNNER_HEALTH_MAX_AGE_SEC default 720 (skip dispatch if a run is newer)
#   GH_API                    default https://api.github.com
set -euo pipefail

repo="${GITHUB_REPOSITORY:-r3dlex/github-runners-for-repo}"
ref="${RUNNER_HEALTH_REF:-main}"
max_age="${RUNNER_HEALTH_MAX_AGE_SEC:-720}"
api="${GH_API:-https://api.github.com}"
token="${GH_TOKEN:-${GITHUB_TOKEN:-}}"

if [ -z "$token" ]; then
  echo "GH_TOKEN or GITHUB_TOKEN is required" >&2
  exit 2
fi

auth_header="Authorization: Bearer ${token}"
accept_header="Accept: application/vnd.github+json"
version_header="X-GitHub-Api-Version: 2022-11-28"

runs_json="$(
  curl -fsSL \
    -H "$auth_header" \
    -H "$accept_header" \
    -H "$version_header" \
    "${api}/repos/${repo}/actions/workflows/runner-health.yml/runs?per_page=1"
)"

python3 - "$runs_json" "$max_age" <<'PY'
import json
import sys
from datetime import datetime, timezone

payload = json.loads(sys.argv[1])
max_age = int(sys.argv[2])
runs = payload.get("workflow_runs") or []
if not runs:
    raise SystemExit(0)
created = runs[0].get("created_at") or ""
if not created:
    raise SystemExit(0)
stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
age = (datetime.now(timezone.utc) - stamp).total_seconds()
# Exit 10 means "recent enough; do not dispatch".
raise SystemExit(10 if age < max_age else 0)
PY
status=$?
if [ "$status" -eq 10 ]; then
  echo "runner-health ran recently; skip dispatch"
  exit 0
fi
if [ "$status" -ne 0 ]; then
  echo "could not read recent runner-health runs" >&2
  exit "$status"
fi

curl -fsSL -X POST \
  -H "$auth_header" \
  -H "$accept_header" \
  -H "$version_header" \
  "${api}/repos/${repo}/actions/workflows/runner-health.yml/dispatches" \
  -d "{\"ref\":\"${ref}\"}"
echo "dispatched runner-health on ${repo}@${ref}"
