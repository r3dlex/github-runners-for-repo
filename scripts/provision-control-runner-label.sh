#!/usr/bin/env bash
# provision-control-runner-label.sh — mark dedicated runners for probe/watch jobs.
#
# Probe and GCP-watch jobs run on [self-hosted, r3dlex-control] so their wait
# does not occupy a Linux build slot. A control runner must NOT carry the
# Linux label: build jobs request Linux, and a runner that has both labels
# would still take build work.
#
# Lists both org runners and repo-scoped runners for
# r3dlex/github-runners-for-repo. The live control runner r3dlex-control-1
# is repo-scoped, so an org-only listing does not see it.
#
# Dry-run by default. Pass --apply to add the label. The token is read from
# GH_TOKEN or GITHUB_TOKEN and is never placed on argv. Busy runners are
# skipped. This script does not install a runner and does not remove Linux.
# Host installation is a separate step and needs the owner's OK.
#
#   GH_TOKEN=... scripts/provision-control-runner-label.sh
#   GH_TOKEN=... scripts/provision-control-runner-label.sh --apply
set -euo pipefail

apply=0
if [ "${1:-}" = "--apply" ]; then
  apply=1
elif [ "${1:-}" != "" ]; then
  echo "unknown argument: $1" >&2
  exit 1
fi

if [ -z "${GH_TOKEN:-${GITHUB_TOKEN:-}}" ]; then
  echo "GH_TOKEN or GITHUB_TOKEN is required" >&2
  exit 2
fi

GITHUB_ORG="${GITHUB_ORG:-r3dlex}" \
GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-r3dlex/github-runners-for-repo}" \
GH_API="${GH_API:-https://api.github.com}" \
APPLY="$apply" \
python3 - <<'PY'
import json
import os
import sys
import urllib.error
import urllib.request

org = os.environ.get("GITHUB_ORG", "r3dlex")
repo = os.environ.get("GITHUB_REPOSITORY", "r3dlex/github-runners-for-repo")
token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
api = os.environ.get("GH_API", "https://api.github.com")
apply = os.environ.get("APPLY") == "1"
label = "r3dlex-control"
headers = {
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {token}",
    "X-GitHub-Api-Version": "2022-11-28",
}

def call(method: str, url: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}

def list_runners(scope: str, url: str) -> list[dict]:
    try:
        payload = call("GET", url)
    except urllib.error.HTTPError as error:
        print(f"{scope}: listing failed ({error.code})", file=sys.stderr)
        raise SystemExit(1) from error
    except urllib.error.URLError as error:
        print(f"{scope}: listing failed ({error.reason})", file=sys.stderr)
        raise SystemExit(1) from error
    runners = payload.get("runners") or []
    print(f"{scope}: {len(runners)} runner(s)")
    return runners

org_runners = list_runners("org", f"{api}/orgs/{org}/actions/runners?per_page=100")
repo_runners = list_runners("repo", f"{api}/repos/{repo}/actions/runners?per_page=100")
if not org_runners and not repo_runners:
    raise SystemExit("no org or repo runners returned")

seen: set[tuple[str, int]] = set()
for scope, runners, label_url in (
    ("org", org_runners, lambda runner_id: f"{api}/orgs/{org}/actions/runners/{runner_id}/labels"),
    ("repo", repo_runners, lambda runner_id: f"{api}/repos/{repo}/actions/runners/{runner_id}/labels"),
):
    for runner in runners:
        runner_id = int(runner["id"])
        key = (scope, runner_id)
        if key in seen:
            continue
        seen.add(key)
        name = runner.get("name") or ""
        labels = [item.get("name") for item in runner.get("labels") or []]
        prefix = f"{scope} {name} (id {runner_id})"
        if label in labels:
            print(f"{prefix}: already has {label}")
            continue
        if "Linux" in labels:
            print(f"{prefix}: has Linux; refuse to add {label}")
            continue
        if runner.get("busy"):
            print(f"{prefix}: busy; skip")
            continue
        if not apply:
            print(f"{prefix}: would add {label}")
            continue
        call("POST", label_url(runner_id), {"labels": [label]})
        print(f"{prefix}: added {label}")
PY
